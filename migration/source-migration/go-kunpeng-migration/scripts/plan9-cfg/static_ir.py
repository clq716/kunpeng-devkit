"""把已有 CPG 的到达定义投影为函数内唯一的值 ID，保留控制、访存、位宽和缺口。"""

from collections import defaultdict, deque

from plan9_calls import unknown_clobber
from plan9_isa import GPRS, VECTOR_OPERATIONS, VECTOR_WIDTHS, WIDE_PRODUCTS, integer_immediate, unit
from plan9_relations import memory_events


def short(node):
    """与 brief 站点共用 block/instruction ID。"""
    return "/".join(node.rsplit("/", 2)[-2:])


def _reference(definition, register, entry):
    return ("entry" if definition == entry else short(definition)) + ":" + register


def _input(op, operand):
    name = operand.get("register")
    register = unit(name) if name else None
    choices = op["reads"].get(register, ())
    if len(choices) > 1:
        # 基本块入口的合流值只在本块内共享。保留所有前驱定义，不任选其中一个。
        merged = op["block"] + ":in:" + register
        op.setdefault("merged", {})[merged] = choices
        return merged
    return choices[0] if len(choices) == 1 else None


def _address(op, address):
    """显式区分基址、索引和真正的数据输入。多来源保存在 reads，不能猜一种绑定。"""
    for key in ("base", "index"):
        value = _input(op, {"register": address.get(key)})
        if value is not None:
            op[key] = value
    if not address.get("symbol"):
        op["offset"] = address.get("offset", 0)
        op["scale"] = address.get("scale") or 1


def _vector_inputs(op):
    """统一破坏式 SSE 和独立目的 AVX。只为未掩码、等宽的寄存器运算投影数据源。"""
    lane = op.get("lane_effect") or {}
    if lane and not lane.get("group_bits"):
        op["kind"] = VECTOR_OPERATIONS.get(op["kind"], op["kind"])
    if not (lane or op["kind"] == "move") or lane.get("mask") or op.get("accesses"):
        return
    operands = op["operands"]
    width = op["write_width"]
    if (not op.get("result") or width != op["width"] or not operands
            or VECTOR_WIDTHS.get(operands[-1].get("register")) != width):
        return
    data = [a for a, role in zip(operands, op["roles"]) if role in ("read", "read-write")
            and a["kind"] != "immediate"]
    if not 1 <= len(data) <= 3 or any(VECTOR_WIDTHS.get(a.get("register")) != width for a in data):
        return
    if lane:
        op["lane_bits"] = lane["lane_bits"]
    if len(data) == 3:
        # 三输入按 src/src2/old 或 src/src2/src3 分别连接，不能伪造双目运算。
        return
    op["lhs"] = _input(op, data[-1])
    if len(data) == 2:
        op["rhs"] = _input(op, data[0])


def _product_values(op, layout):
    """乘法两半共用同一次输入读取。目的重合时只能观察到一个结果，不能发布完整乘积。"""
    source, lo, hi = layout
    args = op["operands"]
    if not isinstance(lo, str):
        lo, hi = (unit(args[i].get("register")) for i in (lo, hi))
    if lo == hi or lo not in op["writes"] or hi not in op["writes"]:
        return
    value = _input(op, {"register": source})
    if value and op.get("src"):
        op.update(multiplicand=value, product_lo=op["writes"][lo], product_hi=op["writes"][hi])


def _operation(ins, block, entry, flow):
    ident = ins["id"]
    oid = short(ident)
    reads = {
        reg: sorted(_reference(d, reg, entry) for d in flow.defs(ident, reg))
        for reg in ins["reads"]
    }
    writes = {reg: _reference(ident, reg, entry) for reg in ins["writes"]}
    op = {
        "id": oid, "block": block, "line": ins["line"], "opcode": ins["op"],
        "kind": ins["operation"], "width": ins["width_bits"], "write_width": ins["write_width_bits"],
        "roles": ins["roles"], "reads": reads, "writes": writes,
        "operands": [{k: v for k, v in a.items() if k != "raw"} for a in ins["operands"]],
        "gaps": list(ins["gaps"]),
    }
    if "constant_result" in ins:
        op["constant_result"] = ins["constant_result"]
    if ins.get("source_file"):
        op["source_file"] = ins["source_file"]
    if ins.get("call_effect"):
        op["call_effect"] = ins["call_effect"]
    if ins.get("repeat"):
        repeat = ins["repeat"]
        op["repeat"] = dict(repeat, prefix=short(repeat["prefix"]))
        op["prefix_event"] = op["repeat"]["prefix"]
        for key in ("source", "destination", "count", "direction"):
            op[key] = _input(op, {"register": repeat[key]})
    for key in ("extension", "lane_effect", "undefined_flags", "encoding_evidence", "traps",
                "preserved_flags", "undefined_flag_inputs", "result_requires_nonzero"):
        if ins.get(key):
            op[key] = ins[key]
    if op["kind"] == "opaque" and not op["gaps"]:
        op["gaps"].append("unmodelled-operation")
    accesses = ins["memory"]
    if accesses:
        op["accesses"] = [{k: v for k, v in a.items() if k != "address"} for a in accesses]
        if len(accesses) == 1:
            access_kind = accesses[0]["access"]
            if access_kind != "unknown":
                op["memory"] = access_kind
            _address(op, accesses[0]["address"])
            if "read" in access_kind:
                op["loaded"] = oid + ":memory"
    # 多目的操作保留完整 writes。只有唯一的显式寄存器目的才可作为单值参与连接。
    single = sum(role in ("write", "read-write") for role in ins["roles"]) == 1
    for pos, (operand, role) in enumerate(zip(ins["operands"], ins["roles"])):
        if role == "address":
            _address(op, operand)
        if single and role in ("write", "read-write") and operand.get("register"):
            name = unit(operand["register"])
            op["result"] = writes.get(name)
            if role == "read-write":
                op["old"] = _input(op, operand)
        if pos < 3 and role == "read":
            key = ("src", "src2", "src3")[pos]
            if (value := integer_immediate(operand)) is not None:
                value = ins.get("stack_immediate", value)
                if pos == 0:
                    op["constant"] = value
                op[key] = "const:" + str(value)
            elif operand["kind"] == "memory":
                op[key] = op.get("loaded")
            else:
                op[key] = _input(op, operand)
    _vector_inputs(op)
    if op["kind"] in WIDE_PRODUCTS and not op["gaps"]:
        _product_values(op, WIDE_PRODUCTS[op["kind"]])
    for flag in ("CF", "OF", "DF"):
        if flag in reads:
            op[flag.lower() + "_in"] = _input(op, {"register": flag})
        if flag in writes and flag not in ins.get("undefined_flags", ()):
            op[flag.lower() + "_out"] = writes[flag]
    # 内存读改写产生新值，不能把它的源操作数当成最终写回值。
    if op.get("memory") == "write" and op["kind"] in ("copy", "push"):
        op["store"] = op.get("src")
    op = {k: v for k, v in op.items() if v is not None}
    if accesses:
        op["events"] = memory_events(op)
    return op


def _constants(ops):
    """按值 ID 沿复制关系转发整寄存器常量，避免依赖基本块的存放顺序。"""
    known, copies = {}, defaultdict(list)
    for op in ops:
        result = op.get("result")
        width = op["write_width"]
        if (op["gaps"] or not result or width not in (32, 64) or op.get("lane_effect")
                or result.rsplit(":", 1)[-1] not in GPRS):
            continue
        if type(op.get("constant_result")) is int:
            known[result] = op["constant_result"] % (1 << width)
        elif op["kind"] == "copy" and not op.get("extension"):
            if type(op.get("constant")) is int:
                known[result] = op["constant"] % (1 << width)
            elif "src" in op:
                copies[op["src"]].append((result, width))
    queue = deque(known)
    while queue:
        source = queue.popleft()
        for result, width in copies[source]:
            if result not in known:
                known[result] = known[source] % (1 << width)
                queue.append(result)
    for op in ops:
        if op["gaps"]:
            continue
        for role in ("old", "src"):
            if op.get(role) in known:
                op[role + "_constant"] = known[op[role]]


def _memory_inputs(by_id, calls, edges, dependents):
    """可能的别名只用于撤销依赖内存的证明，绝不用于认定两次访问同址。"""
    readers = {oid for oid, effect in calls.items() if effect.get("return_definitions")
               and any("read" in mode for mode in effect.get("memory_accesses", ()))}
    if not readers:
        return
    for oid, op in by_id.items():
        modes = calls.get(oid, {}).get("memory_accesses")
        if modes is not None:
            if any("write" in mode for mode in modes):
                source = (oid, "returns") if calls[oid].get("return_definitions") else oid
                dependents[source].add((oid, "memory"))
        elif unknown_clobber(op) or any("write" in m["access"] for m in op.get("accesses", ())):
            dependents[oid].add((oid, "memory"))
    for edge in edges:
        if edge["kind"] != "may_alias" or edge["from"] == "entry":
            continue
        state, use = (edge["from"], "memory"), edge["to"]
        dependents[state].add((use, "memory"))
        if use in readers:
            dependents[state].add((use, "returns"))


def _propagate(seeds, dependents):
    queue = deque(seeds)
    while queue:
        for use in dependents.get(queue.popleft(), ()):
            if use not in seeds:
                seeds.add(use)
                queue.append(use)
    return seeds


def uncertainty_graph(by_id, edges):
    """构造不确定性传播图。分析与缺口归因共享同一套条件码、调用和可能别名规则。"""
    calls = {oid: op["call_effect"] for oid, op in by_id.items() if op.get("call_effect")}
    dependents = defaultdict(set)
    missing = {oid for oid, op in by_id.items() if op["gaps"]}
    conditional = set()
    for oid, op in by_id.items():
        for flag in op.get("preserved_flags", ()):
            dependents[oid].add((oid, flag))
        if not (flags := op.get("undefined_flag_inputs")):
            continue
        if oid in calls:
            if set(flags).intersection(calls[oid].get("inputs", ())):
                missing.add((oid, "returns"))
        else:
            missing.add(oid)
    for edge in edges:
        src, dest = edge["from"], edge["to"]
        if edge["kind"] != "reaching_def" or src == "entry":
            continue
        register = edge["value"]
        source = by_id[src]
        guarded = (calls and source.get("result_requires_nonzero")
                   and source["writes"].get(register) == source.get("result"))
        if register in by_id[src].get("preserved_flags", ()):
            src = (src, register)
        elif src in calls:
            if register == "SP" and calls[src].get("restores_frame_base"):
                continue
            if register in calls[src].get("return_definitions", {}):
                src = (src, "returns")
        if register in by_id[dest].get("preserved_flags", ()):
            dest = (dest, register)
        elif dest in calls and register in calls[dest].get("inputs", ()):
            dest = (dest, "returns")
        if guarded:
            conditional.add(dest)
        dependents[src].add(dest)
    _memory_inputs(by_id, calls, edges, dependents)
    # 条件结果可用于描述局部行为，但不能作无条件返回值的依据。ZF 不依赖扫描结果。
    if conditional:
        reach = _propagate(conditional, dependents)
        missing.update((oid, "returns") for oid in calls if (oid, "returns") in reach)
    return missing, dependents


def _unknown_inputs(by_id, edges):
    missing, dependents = uncertainty_graph(by_id, edges)
    _propagate(missing, dependents)
    for oid, op in by_id.items():
        if oid in missing and not op["gaps"]:
            op["gaps"].append("depends-on-unknown-value")
        if op.get("call_effect") and (oid, "returns") in missing:
            # 同一个叶在不同调用点的证明独立。不能改写原 CPG 可重放的条件摘要。
            op["call_effect"] = dict(op["call_effect"], unknown_inputs=True)
            op["call_effect"].pop("return_definitions", None)
        for flag in op.get("preserved_flags", ()):
            if (oid, flag) in missing:
                op.pop(flag.lower() + "_out", None)
                op.setdefault("unknown_flags", []).append(flag)


def lower(function, flow, edges):
    """输出可达操作与对应的数据/控制依赖。缺口沿定义使用边传播，别名边仅代表可能。"""
    entry = function["id"]
    if any("roles" not in ins or "write_width_bits" not in ins
           for b in function["blocks"] if b["reachable"] for ins in b["instructions"]):
        raise ValueError(f"{entry}: missing typed roles; rebuild with run.py or replay with analyze.py --cpg")
    operations = [_operation(ins, b["id"], entry, flow)
                  for b in function["blocks"] if b["reachable"] for ins in b["instructions"]]
    by_id = {op["id"]: op for op in operations}
    if not operations or len(by_id) != len(operations):
        raise ValueError(f"{entry}: missing reachable instructions or duplicate ids")
    for reg, definitions in function.get("caller_live_out", {}).items():
        for definition in definitions:
            op = by_id[short(definition)]
            op.setdefault("used_by_caller", []).append(op["writes"][reg])
    _unknown_inputs(by_id, edges)
    _constants(operations)
    for op in operations:
        if op.get("result_requires_nonzero") and op.get("src_constant", 0) % (1 << op["width"]):
            op.pop("result_requires_nonzero")
    return operations, edges


def edge_index(cpg):
    """一次索引整个包。函数局部只保留有用边，绝不将 may_alias 解释为已证同址。"""
    indexed = defaultdict(list)
    nodes = {}
    for fn in cpg["functions"]:
        fid = fn["id"]
        nodes[fid] = (fid, "entry")
        for block in fn["blocks"]:
            nodes[fid + "/" + block["id"]] = (fid, block["id"])
            for ins in block["instructions"]:
                nodes[ins["id"]] = (fid, short(ins["id"]))
    for edge in cpg["edges"]:
        if edge["kind"] not in {"reaching_def", "may_alias", "loop_carried", "control_dependency"}:
            continue
        source = nodes.get(edge["from"])
        target = nodes.get(edge["to"])
        if source and target and source[0] == target[0]:
            indexed[source[0]].append({**edge, "from": source[1], "to": target[1]})
    for edges in indexed.values():
        edges.sort(key=lambda e: (e["to"], e["from"], e["kind"], e.get("value", "")))
    return indexed


def regions(function):
    """输出全部自然循环、基本块、入口出口与活跃集，指令细节只存一份。"""
    for region in function["regions"]:
        yield {**{k: v for k, v in region.items()
                  if k not in ("memory", "instructions", "gaps", "id", "predicates")},
               "id": region["id"].rsplit("/", 1)[-1],
               "predicates": [short(x) for x in region["predicates"]],
               "instructions": [short(x) for x in region["instructions"]]}
