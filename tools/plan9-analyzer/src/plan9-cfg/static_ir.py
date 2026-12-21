"""把已有 CPG 的到达定义投影为函数内唯一的值 ID，保留控制、访存、位宽和缺口。"""

from collections import Counter, defaultdict, deque
from graphlib import CycleError, TopologicalSorter
from itertools import chain

from plan9_calls import frame_bytes, matches_arg_size, plain_entry, retry_path, stack_change, unknown_memory
from plan9_isa import (
    CONDITIONS, GPRS, TRAPS, VECTOR_OPERATIONS, VECTOR_SEGMENTS, VECTOR_UNITS, VECTOR_WIDTHS, WIDE_PRODUCTS,
    ZERO_FLAG_FROM_RESULT, CPU_REGISTER_READS, FORMULA_UNKNOWN, ORDERED_STRING_INDICES, condition_holds,
    effective_address, integer_immediate, literal_immediate, lookup, packed_compare, preserves_vector_low, unit,
)
from plan9_flow import edge_excludes
from plan9_gc_safety import fp_address, offset, simple_address
from plan9_provenance import BlockAddresses, merged_input, uses_high_byte
from plan9_relations import access_bytes, access_width, memory_events, vector_read_segments, vector_transfer, vector_write_segments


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
        merged = merged_input(op["block"], register)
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


def _compare_predicate(op, lane):
    """比较谓词按 ISA 声明直接投影；只发布约束集内的字符串，编号谓词保持缺口。"""
    evidence = packed_compare(op["kind"], op["width"], op["operands"], op["gaps"], lane)
    if evidence:
        op["predicate"] = evidence[1]


def _mask_extract(op):
    """掩码提取写 GPR，不能当向量写：核对唯一向量源、GPR 目的与通道证据后再投影字段。"""
    if op["gaps"] or op["kind"] != "extract-mask" or op["write_width"] != 32 or op.get("accesses"):
        return
    operands = op["operands"]
    if (op["roles"] != ["read", "write"] or len(operands) != 2 or not op.get("result")
            or operands[1].get("register") not in GPRS
            or VECTOR_WIDTHS.get(operands[0].get("register")) != op["width"]):
        return
    lane = op.get("lane_effect") or {}
    bits = lane.get("source_lane_bits")
    if (lane.get("operation") != op["kind"] or lane.get("mask") or lane.get("group_bits")
            or type(bits) is not int or bits <= 0 or op["width"] % bits
            or type(lane.get("select_bit")) is not int or lane["select_bit"] != bits - 1 or lane.get("lane_bits") != 1
            or lane.get("lanes") != op["width"] // bits or lane.get("inputs") != [0]
            or lane.get("output") != 1 or not op.get("src")):
        return
    op["source_lane_bits"] = bits
    op["select_bit"] = lane["select_bit"]


def _vector_inputs(op):
    """统一破坏式 SSE 和独立目的 AVX。只投影已核对宽度和源顺序的未掩码运算及其比较谓词。"""
    lane = op.get("lane_effect") or {}
    if lane and not lane.get("group_bits"):
        op["kind"] = VECTOR_OPERATIONS.get(op["kind"], op["kind"])
    if not (lane or op["kind"] == "move") or lane.get("mask"):
        return
    operands = op["operands"]
    width = op["write_width"]
    if (not op.get("result") or width != op["width"] or not operands
            or VECTOR_WIDTHS.get(operands[-1].get("register")) != width):
        return
    if op.get("accesses"):
        # 内存源与算术结果是两个值。仅接受指令表明确给出的二元源序，
        # 排除窄读、广播、分组、掩码及多个地址。
        order = lane.get("source_order")
        if (op["gaps"] or op.get("memory") != "read" or access_width(op, explicit=True) != width
                or lane.get("group_bits") or order not in ([0, 1], [1, 0])
                or lane.get("inputs") != [0, 1] or lane.get("access_bits") != width):
            return
        pos = op["accesses"][0].get("operand")
        if (pos not in order or lane.get("memory_operand") != pos or operands[pos]["kind"] != "memory"
                or VECTOR_WIDTHS.get(operands[1 - pos].get("register")) != width):
            return
        op["lane_bits"] = lane["lane_bits"]
        _compare_predicate(op, lane)
        op["lhs"], op["rhs"] = (op["loaded"] if i == pos else _input(op, operands[i]) for i in order)
        return
    data = [a for a, role in zip(operands, op["roles"]) if role in ("read", "read-write")
            and a["kind"] != "immediate"]
    if not 1 <= len(data) <= 3 or any(VECTOR_WIDTHS.get(a.get("register")) != width for a in data):
        return
    if lane:
        op["lane_bits"] = lane["lane_bits"]
        _compare_predicate(op, lane)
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
    if ins.get("macro_id"):
        op["macro_id"] = ins["macro_id"]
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
            _address(op, effective_address(operand, lea=True))
        if single and role in ("write", "read-write") and operand.get("register"):
            name = unit(operand["register"])
            op["result"] = writes.get(name)
            if role == "read-write":
                op["old"] = _input(op, operand)
        if pos < 3 and role == "read":
            key = ("src", "src2", "src3")[pos]
            if (value := integer_immediate(operand, ins)) is not None:
                value = ins.get("stack_immediate", value)
                if pos == 0:
                    op["constant"] = value
                op[key] = "const:" + str(value)
            elif operand["kind"] == "memory":
                op[key] = op.get("loaded")
            else:
                op[key] = _input(op, operand)
    if op["kind"] in ("atomic-exchange", "exchange-add") and not op["gaps"] and not uses_high_byte(op):
        # 两者都把读出的同宽旧值交给寄存器。只有交换把原寄存器值直接存回内存。
        register = next(a for a in op["operands"] if a["kind"] == "register")
        op["src"] = _input(op, register)
        op["result"] = writes.get(unit(register["register"]))
        if op["kind"] == "atomic-exchange":
            op["store"] = op["src"]
    elif op["kind"] == "compare-exchange" and not op["gaps"]:
        op["old"] = _input(op, {"register": "AX"})
        op["result"] = writes.get("AX")
        op["zf_out"] = writes.get("ZF")
    elif op["kind"] == "cpuid" and not op["gaps"]:
        op["leaf_in"] = _input(op, {"register": "AX"})
        op["subleaf_in"] = _input(op, {"register": "CX"})
        for reg, field in (("AX", "out_ax"), ("BX", "out_bx"), ("CX", "out_cx"), ("DX", "out_dx")):
            op[field] = writes.get(reg)
    _vector_inputs(op)
    _mask_extract(op)
    if op["kind"] in WIDE_PRODUCTS and not op["gaps"]:
        _product_values(op, WIDE_PRODUCTS[op["kind"]])
    for flag in ("CF", "OF", "DF"):
        if flag in reads:
            op[flag.lower() + "_in"] = _input(op, {"register": flag})
        if flag in writes and flag not in ins.get("undefined_flags", ()):
            op[flag.lower() + "_out"] = writes[flag]
    # 内存读改写产生新值，不能把它的源操作数当成最终写回值。
    if op.get("memory") == "write" and (op["kind"] in ("copy", "push") or vector_transfer(op)):
        op["store"] = op.get("src")
    op = {k: v for k, v in op.items() if v is not None}
    if accesses:
        op["events"] = memory_events(op)
    return op


def _scalar_operands(function, operations, *, addresses):
    """等宽双寄存器结果不依赖函数形态。需要地址证据时再区分 FP 加载、纯基址读改写。"""
    previous = None
    for op in operations:
        prev, previous = previous, op
        if addresses and prev and op["kind"] == "return" and prev["block"] == op["block"]:
            op["previous_event"] = prev["id"]
        if (op["gaps"] or op.get("used_by_caller") or not op["width"]
                or op["width"] != op["write_width"]):
            continue
        args = op["operands"]
        if "memory" not in op:
            if (op.get("result") and len(args) == 2 and not uses_high_byte(op)
                    and all(a.get("register") in GPRS and a["register"] != "SP" for a in args)):
                op["local_result"] = op["result"]
            continue
        if not addresses or uses_high_byte(op) or access_width(op, explicit=True) != op["width"]:
            continue
        pos = op["accesses"][0].get("operand")
        if (op["kind"] == "set" and op["memory"] == "write" and pos == 0 and len(args) == 1
                and fp_address(args[0]) and CONDITIONS.get(op["opcode"][3:], (None,))[0] == "ZF==1"):
            op["fp_offset"] = offset(args[0])
            op["predicate"] = "equal"
            op["zf_in"] = _input(op, {"register": "ZF"})
            continue
        if len(args) != 2:
            continue
        src, dst = args
        if (op["memory"] == "read" and pos == 0 and op["roles"] == ["read", "write"]
                and fp_address(src)
                and dst.get("register") in GPRS and dst["register"] != "SP"):
            op["fp_offset"] = offset(src)
            op["fp_end"] = op["fp_offset"] + op["width"] // 8
        elif (op["memory"] == "write" and pos == 1 and op["roles"] == ["read", "write"]
              and fp_address(dst)
              and src.get("register") in GPRS and src["register"] != "SP"):
            op["fp_offset"] = offset(dst)
        elif (op["kind"] == "copy" and op["memory"] == "read" and pos == 0
              and op["roles"] == ["read", "write"] and simple_address(src)
              and src.get("base") in GPRS and src["base"] != "SP" and not src.get("symbol")
              and not offset(src) and op.get("base")
              and dst.get("register") in GPRS and dst["register"] != "SP"):
            op["direct_base"] = op["base"]
        elif (op["memory"] == "read-write" and (pos == 1 or op["kind"] == "atomic-exchange" and pos == 0)
              and (op["roles"] == ["read", "read-write"] or op["kind"] in ("atomic-exchange", "exchange-add"))):
            reg_arg, mem_arg = (dst, src) if pos == 0 else (src, dst)
            if (reg_arg.get("register") in GPRS and simple_address(mem_arg) and mem_arg.get("base") in GPRS
                    and reg_arg["register"] != "SP" and mem_arg["base"] != "SP" and not mem_arg.get("symbol")
                    and not offset(mem_arg) and op.get("base")):
                op["direct_base"] = op["base"]
                if (function.get("complete_instruction_order") is True and prev and prev["block"] == op["block"]
                        and prev["kind"] == "lock-prefix" and not prev["gaps"]):
                    op["prefix_event"] = prev["id"]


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
    return known


def _memory_outputs(effect):
    """调用点上读取内存的返回寄存器。旧导出没有依赖明细时按全部已证返回值处理。"""
    dependencies = effect.get("return_dependencies")
    if dependencies is None:
        return set(effect.get("return_definitions", {}))
    return {register for register, dependency in dependencies.items() if dependency["memory"]}


def _input_outputs(effect, value):
    """调用点上依赖入口寄存器或标志 value 的输出状态：返回寄存器，或 "writes"（被调方的内存写入）。"""
    dependencies = effect.get("return_dependencies")
    outputs = [register for register in effect.get("return_definitions", {})
               if dependencies is None or value in dependencies[register]["registers"]
               or value in dependencies[register]["flags"]]
    write = effect.get("write_dependencies")
    if write is not None and (value in write["registers"] or value in write["flags"]):
        outputs.append("writes")
    return outputs


def _declared_write(oid, effect):
    if any("write" in mode for mode in effect.get("memory_accesses") or ()):
        return (oid, "writes") if "write_dependencies" in effect else oid


def _memory_links(edges, dependents, *channel):
    """按已有的可能别名边传递内存依赖。独立的写入通道不引入调用方的隐式内存状态。"""
    for edge in edges:
        if edge["kind"] != "may_alias" or edge["from"] == "entry":
            continue
        state, use = (edge["from"], "memory", *channel), edge["to"]
        dependents[state].add((use, "memory", *channel))
        yield state, use


def _memory_inputs(by_id, calls, edges, dependents):
    """可能的别名只用于撤销依赖内存的证明，绝不用于认定两次访问同址。"""
    readers = {oid: outputs for oid, effect in calls.items() if (outputs := _memory_outputs(effect))
               and any("read" in mode for mode in effect.get("memory_accesses", ()))}
    # 读改写、先读后写的被调方，其写回内容同样依赖调用时的内存。
    rewriting = {oid for oid, effect in calls.items() if effect.get("write_dependencies", {}).get("memory")}
    if not readers and not rewriting:
        return
    for oid, op in by_id.items():
        effect = calls.get(oid, {})
        if effect.get("memory_accesses") is not None:
            if source := _declared_write(oid, effect):
                dependents[source].add((oid, "memory"))
        elif unknown_memory(op) or any("write" in m["access"] for m in op.get("accesses", ())):
            dependents[oid].add((oid, "memory"))
    for state, use in _memory_links(edges, dependents):
        for register in readers.get(use, ()):
            dependents[state].add((use, register))
        if use in rewriting:
            dependents[state].add((use, "writes"))


def _fixed_store_loops(by_id, edges):
    """只去掉单块纯写循环的内存自依赖。每轮写相同字节，最后一轮覆盖先前各轮。"""
    loops = {e["from"] for e in edges if e["kind"] == "loop_carried"
             and e["from"] == e["to"] and e.get("value") == "@memory"}
    addresses, stores = BlockAddresses(), set()
    for op in by_id.values():
        block = op["block"]
        if block not in loops:
            continue
        if op["kind"] == "call" or unknown_memory(op):
            loops.discard(block)
        elif op.get("accesses"):
            if op.get("memory") != "write" or not access_bytes(op, addresses):
                loops.discard(block)
                continue
            # 入口定义在循环内不变。拒绝合流、循环内的重新定义及无法核对的隐式地址。
            arg = op["operands"][op["accesses"][0]["operand"]]
            for key in ("base", "index") if arg.get("index") else ("base",):
                reg = arg.get(key)
                if (reg not in GPRS or op.get(key) != "entry:" + reg
                        or op["reads"].get(reg) != [op[key]]):
                    loops.discard(block)
                    break
            else:
                stores.add(block)
    return loops & stores


def _memory_predecessors(by_id, edges):
    """按访存与唯一寄存器定义排序。寄存器依赖只约束归约顺序，不传递写入。"""
    positions = {oid: i for i, oid in enumerate(by_id)}
    memory, order = defaultdict(set), defaultdict(set)
    fixed = None
    for edge in edges:
        source, use = edge["from"], edge["to"]
        if source == "entry" or edge["kind"] not in ("may_alias", "reaching_def"):
            continue
        src, dest = by_id[source]["block"], by_id[use]["block"]
        if src == dest and positions[source] < positions[use]:
            continue
        if edge["kind"] == "may_alias":
            if src == dest:
                if fixed is None:
                    fixed = _fixed_store_loops(by_id, edges)
                if src in fixed:
                    continue
            memory[dest].add(src)
        elif edge["value"] not in GPRS or len(by_id[use]["reads"].get(edge["value"], ())) != 1:
            continue
        order[dest].add(src)
    if not memory:
        return {}, set()
    schedule = TopologicalSorter(order)
    try:
        schedule.prepare()
    except CycleError:
        # 环及其后继不沿用上次迭代的地址。图中不依赖环的前缀仍可排序。
        pass
    pred = {}
    while ready := schedule.get_ready():
        for block in ready:
            pred[block] = memory.get(block, ())
        schedule.done(*ready)
    return pred, memory.keys() - pred.keys()


def _incoming_memory_inputs(pred, reads, writes, dependents):
    """只传递跨块读需要的字节。may_alias 给出可达方向，是否重叠仍由地址键决定。"""
    needed = Counter(key for block in reads.values() for key, _ in block)
    remaining = Counter(src for parents in pred.values() for src in parents)
    exits = {}
    for block, parents in pred.items():
        current = {}
        for src in parents:
            remaining[src] -= 1
            prior = exits[src] if remaining[src] else exits.pop(src)
            if not current:
                # 单后继直接移交，避免沿长直链反复复制整个栈或内存。
                current = prior.copy() if remaining[src] else prior
                continue
            for key, writer in prior.items():
                old = current.get(key)
                if old is None:
                    current[key] = writer
                elif old != writer:
                    # 多路径上的不同来源共用一个状态，不为每次回读展开全部写点。
                    joined = (block, "byte", key)
                    if old != joined:
                        dependents[old].add(joined)
                    dependents[writer].add(joined)
                    current[key] = joined
        for key, use in reads.get(block, ()):
            if key in current:
                dependents[current[key]].add(use)
            needed[key] -= 1
            if not needed[key]:
                current.pop(key, None)
        if remaining[block]:
            current.update((key, src) for key, src in writes[block].items() if needed[key])
            exits[block] = current


def _continue_merged_addresses(addresses, by_id, blocks, pred, load_cfg):
    """仅为内存字节键连接相邻块的合流基址和变址，不更改 IR 值 ID。"""
    merged = defaultdict(dict)
    for op in by_id.values():
        if not op.get("merged") or not op.get("memory"):
            continue
        block = op["block"]
        for reg, definitions in op["reads"].items():
            if reg not in GPRS or len(definitions) < 2:
                continue
            name = merged_input(block, reg)
            if name not in (op.get("base"), op.get("index")):
                continue
            item = name, definitions
            if op["merged"].get(name) != definitions or merged[block].setdefault(reg, item) != item:
                return
    if len(merged) < 2:
        return
    # 内存令牌会跳过不访存的路径。另查控制流，排除绕入、回边和未知目标。
    positions = {block: i for i, block in enumerate(blocks)}
    incoming, outgoing, direct = Counter(), Counter(), {}
    for edge in load_cfg() or ():
        src, dst = edge["from"], edge.get("to")
        if edge["kind"] == "return" and not dst:
            continue
        if (src not in positions or dst not in positions or positions[src] >= positions[dst]
                or edge.get("unresolved") or edge.get("unresolved_reason")
                or edge.get("target_kind") in ("indirect", "pc-relative")):
            return
        incoming[dst] += 1
        outgoing[src] += 1
        if edge["kind"] == "next" and positions[dst] == positions[src] + 1:
            direct[dst] = src
    for dst, parents in pred.items():
        src = direct.get(dst)
        if not src or incoming[dst] != 1 or outgoing[src] != 1 or parents != {src}:
            continue
        for reg, (name, definitions) in merged.get(dst, {}).items():
            prior = merged.get(src, {}).get(reg)
            if not prior or prior[1] != definitions:
                continue
            if any(reg in op["writes"] or op["kind"] == "call" or unknown_memory(op)
                   for op in map(by_id.get, chain(blocks[src], blocks[dst]))):
                continue
            addresses.forms[name] = addresses.form(prior[0], None, None, 0)


def _explicit_memory_inputs(by_id, edges, seeds, unproven, dependents, load_cfg, calls):
    """先按本块最后写入连接每个字节，只有尚未覆盖的读才需要检查其他块。"""
    # 纯寄存器归因图可省略块与访存字段。没有读事件时无需构建字节覆盖关系。
    if not any(op.get("memory") in ("read", "read-write") for op in by_id.values()):
        return
    writers = {oid: (oid, "memory") if "memory" in unproven.get(oid, ()) else oid
               for oid, op in by_id.items() if op.get("memory") in ("write", "read-write")
               or op.get("gaps") and op["kind"] != "call" and unknown_memory(op)}
    for oid, effect in calls.items():
        if source := _declared_write(oid, effect):
            writers[oid] = source
    if not writers or _propagate(seeds, dependents).isdisjoint(writers.values()):
        return
    pred, blocked = _memory_predecessors(by_id, edges)
    track_stack = any(by_id[oid].get("kind") == "push" for oid in writers)
    reloads, implicit_bases = set(), set()
    blocks, reads, writes = defaultdict(list), defaultdict(list), {}
    for oid, op in by_id.items():
        blocks[op["block"]].append(oid)
    shared = BlockAddresses()
    if pred and load_cfg:
        _continue_merged_addresses(shared, by_id, blocks, pred, load_cfg)
    for block in chain(pred, (b for b in blocks if b not in pred)):
        addresses = shared if block in pred else BlockAddresses()
        latest = writes[block] = {}
        for oid in blocks[block]:
            op = by_id[oid]
            addresses.record(op)
            # 压栈内容未证时，SP 的固定增量仍可连接嵌套压栈和先前保存的栈地址。
            delta = stack_change(op) if track_stack and "SP" in op["writes"] else None
            if type(delta) is int and len(previous := op["reads"].get("SP", ())) == 1:
                if form := addresses.form(previous[0], None, None, delta):
                    addresses.forms[op["writes"]["SP"]] = form
            mode = op.get("memory")
            if oid not in writers and (mode != "read" or not (latest or pred.get(block))):
                continue
            keys = access_bytes(op, addresses, stack_delta=delta)
            if not keys:
                if oid in writers:
                    blocked = blocks.keys()
                elif _narrow_copy_register(op, "read"):
                    reloads.add(oid)
                continue
            if op["kind"] == "push" or oid in calls:
                implicit_bases.add(keys[0][0])
            elif implicit_bases and implicit_bases != {keys[0][0]} and _narrow_copy_register(op, "read"):
                # 压栈和调用写与回读的基址无法归约到同一地址时，保留窄读原有的可能别名依赖。
                reloads.add(oid)
            if mode != "write" and oid not in calls:
                for key in keys:
                    if key in latest:
                        dependents[latest[key]].add(oid)
                    elif pred.get(block):
                        reads[block].append((key, oid))
            if oid in writers:
                for key in keys:
                    latest[key] = writers[oid]
    if reads:
        _incoming_memory_inputs(pred, reads, writes, dependents)
    # 环及其后继不能排序，或某个写无法定位字节时，窄加载仍依赖此前可能传入的未知写。
    for block in blocked:
        reloads.update(oid for oid in blocks[block] if _narrow_copy_register(by_id[oid], "read"))
    if reloads:
        # 未决调用传递此前的写。只有显式写与带写入摘要的调用才是回读来源。
        # 三元组只表示写入的传播路径，避免被条件结果处理当成 (调用点, 输出)。
        for oid, source in writers.items():
            dependents[source].add((oid, "memory", "explicit"))
        for state, use in _memory_links(edges, dependents, "explicit"):
            if use in reloads:
                dependents[state].add(use)


def _propagate(seeds, dependents):
    queue = deque(seeds)
    while queue:
        for use in dependents.get(queue.popleft(), ()):
            if use not in seeds:
                seeds.add(use)
                queue.append(use)
    return seeds


def _unproven_outputs(op):
    """仅公式未知的操作返回公式未证的输出单元。结构未知、输入未知或无缺口的操作返回 None。"""
    if not op["gaps"] or any(not gap.startswith("unmodelled-instruction-formula:") for gap in op["gaps"]):
        return None
    # 压栈、出栈后的 SP 由栈变化决定，是已证输出。
    proven = {"SP"} if stack_change(op) is not None else set()
    outputs = set(op["writes"]) - proven
    # 公式未证的读改写也产生未知内存值。按独立的内存输出状态传播。
    if any("write" in access["access"] for access in op.get("accesses", ())):
        outputs.add("memory")
    return outputs


def _uses_address_register(operand, register):
    return any(unit(operand.get(key)) == register for key in ("base", "index"))


def _narrow_copy_register(op, access):
    """只拆分独立的窄传送。高字节加载会保留低位，地址使用同单元时也需要完整输入。"""
    if (op.get("kind") != "copy" or op.get("memory") != access or op["gaps"]
            or op.get("width") not in (8, 16) or op.get("write_width") != op["width"]
            or op.get("roles") != ["read", "write"] or len(op.get("operands", ())) != 2):
        return
    if access == "read":
        if uses_high_byte(op):
            return
        address, value = op["operands"]
    else:
        value, address = op["operands"]
    register = unit(value.get("register"))
    if register in GPRS and address.get("kind") == "memory" and not _uses_address_register(address, register):
        return register


def _reads_low_only(source, target, register):
    """只忽略本次读取不使用的旧高位；同一寄存器还可能参与数据运算或寻址。"""
    args = target.get("operands", ())
    if args and unit(args[0].get("register")) == register and not target.get("gaps"):
        # 变量计数只取低字节，实际数据宽度不能作为计数宽度。标志仍沿各自的依赖边传播。
        rule = lookup(target.get("opcode"), args)
        if (rule and rule.count_register == register and register not in rule.reads
                and rule.operation == target.get("kind") and tuple(target.get("roles", ())) == rule.roles):
            return not any(unit(arg.get("register")) == register or _uses_address_register(arg, register)
                           for arg in args[1:])
    width = target.get("width")
    if (width not in (8, 16) or width > source["write_width"]
            or source["write_width"] == 8 and uses_high_byte(target, register)):
        return False
    if target.get("kind") in ("compare", "test"):
        return (target["roles"] == ["read", "read"]
                and any(unit(arg.get("register")) == register for arg in args)
                and not any(_uses_address_register(arg, register) for arg in args))
    return _narrow_copy_register(target, "write") == register


def _preserved_inputs(by_id):
    """分离窄写保留的旧高段，以及成组清零高段时各单元保留的低段。"""
    upper, low = {}, set()
    for oid, op in by_id.items():
        if op.get("call_effect"):
            continue
        if preserves_vector_low(op):
            low.add(oid)
        elif not VECTOR_UNITS.isdisjoint(op.get("writes", ())):
            for reg, effect in vector_write_segments(op).items():
                if effect == ("written", "preserve", "preserve"):
                    upper[oid, reg] = (oid, reg, "upper")
        elif op.get("memory") == "read":
            reg = _narrow_copy_register(op, "read")
            if reg and reg != "SP" and reg in op["writes"]:
                upper[oid, reg] = (oid, reg, "upper")
    return upper, low


def uncertainty_graph(by_id, edges, *, load_cfg=None):
    """构造不确定性传播图。分析与缺口归因共享同一套条件码、调用和可能别名规则。

    调用的每个返回寄存器和它的内存写入各是一个状态 (调用点, 寄存器|"writes")，只有依赖未决输入的
    输出及其使用者才继承未知。
    """
    calls = {oid: op["call_effect"] for oid, op in by_id.items() if op.get("call_effect")}
    dependents = defaultdict(set)
    missing, unproven, provisional = set(), {}, set()
    for oid, op in by_id.items():
        if op.get("kind") == "ordered-string-index":
            provisional.add(oid)
        outputs = _unproven_outputs(op)
        if outputs is None:
            if op["gaps"]:
                missing.add(oid)
        elif outputs:
            unproven[oid] = outputs
            missing.update((oid, register) for register in outputs)
        if calls.get(oid, {}).get("write_dependencies", {}).get("unresolved"):
            missing.add((oid, "writes"))
    conditional = set()
    upper, low = _preserved_inputs(by_id)
    reads = {}
    for oid, op in by_id.items():
        for flag in op.get("preserved_flags", ()):
            dependents[oid].add((oid, flag))
        if not (flags := op.get("undefined_flag_inputs")):
            continue
        if oid in calls:
            # 调用点读到未定义标志：只撤回依赖该标志的返回值或内存写入。
            for flag in set(flags).intersection(calls[oid].get("inputs", ())):
                missing.update((oid, output) for output in _input_outputs(calls[oid], flag))
        else:
            missing.add(oid)
    for edge in edges:
        src, dest = edge["from"], edge["to"]
        if edge["kind"] != "reaching_def" or src == "entry":
            continue
        register = edge["value"]
        source = by_id[src]
        # 已配对的读只依赖 TLS 块。普通链接忽略旧寄存器，共享链接先用重定位值覆盖它。
        if (source.get("kind") == "tls-setup" and by_id[dest].get("kind") == "tls-load"
                and register in source["writes"]):
            continue
        origin = src
        guarded = (calls and source.get("result_requires_nonzero")
                   and source["writes"].get(register) == source.get("result"))
        if register == "SP" and "push_offset" in source:
            # 物理 SP 的新值只依赖原 SP 与固定步长，不能把已证槽位当成已证指针。
            src = (src, register)
        elif src in low or register in source.get("preserved_flags", ()):
            src = (src, register)
        elif src in calls:
            if register == "SP" and calls[src].get("restores_frame_base"):
                continue
            if register in calls[src].get("return_definitions", {}):
                src = (src, register)
        if upper and dest not in low and (register in VECTOR_UNITS or register in GPRS):
            high_in = upper.get((origin, register))
            high_out = upper.get((dest, register))
            target = by_id[dest]
            if high_in or high_out:
                if register in VECTOR_UNITS:
                    if dest not in reads:
                        reads[dest] = vector_read_segments(target)
                    size = reads[dest].get(register, 0)
                else:
                    # 通用寄存器保留高位的读取边不参与低位加载。不同宽度的连续窄写仍可能保留前次结果。
                    size = 0 if high_out else 1 if _reads_low_only(source, target, register) else 2
                    if high_in and high_out and source["write_width"] > target["write_width"]:
                        dependents[src].add(high_out)
                if high_out and origin not in low:
                    dependents[high_in or src].add(high_out)
                    if guarded:
                        # BSF/BSR 的条件结果可沿被保留的高位到达后续调用。
                        conditional.add(high_out)
                    if register in unproven.get(origin, ()):
                        dependents[origin, register].add(high_out)
                if high_out and not size:
                    # 仅保留旧高段的定义边不参与低段的数据计算。
                    continue
                # 部分写仍可能保留同一物理寄存器的高段，无法拆分时按整个输入传播。
                partial = not high_out and register in target["writes"]
                if high_in and (size != 1 or partial or target["gaps"] or dest in calls):
                    # 调用没有逐段形参契约，仍按整个输入传播。
                    if dest in calls and register in calls[dest].get("inputs", ()):
                        for output in _input_outputs(calls[dest], register):
                            dependents[high_in].add((dest, output))
                    else:
                        dependents[high_in].add(dest)
        if register == "SP" and "push_offset" in by_id[dest]:
            dest = (dest, register)
        elif dest in low:
            # 整条操作仍报告未决输入。其输出只转发同一物理单元的低段。
            dependents[dest, register].add(dest)
            dest = (dest, register)
        elif register in by_id[dest].get("preserved_flags", ()):
            dest = (dest, register)
        elif dest in calls and register in calls[dest].get("inputs", ()):
            fed = [(dest, output) for output in _input_outputs(calls[dest], register)]
            if guarded:
                conditional.update(fed)
            for target in fed:
                dependents[src].add(target)
            if register in unproven.get(origin, ()):
                dependents[origin, register].update(fed)
            continue
        if guarded:
            conditional.add(dest)
        dependents[src].add(dest)
        # 仅公式未知时，未证输出的使用者先继承未知；同一操作的其他已证输出不从这里获得未知。
        if register in unproven.get(origin, ()):
            dependents[origin, register].add(dest)
    _memory_inputs(by_id, calls, edges, dependents)
    # 暂定的索引公式可能在最终核对时撤回，必须提前保留其写入和回读的传递边。
    if missing or conditional or provisional:
        _explicit_memory_inputs(by_id, edges, missing | conditional | provisional, unproven, dependents, load_cfg, calls)
    # 条件结果可用于描述局部行为，但不能作无条件返回值的依据。ZF 不依赖扫描结果。
    if conditional:
        reach = _propagate(conditional, dependents)
        missing.update(node for node in reach if len(node) == 2 and node[0] in calls)
    return missing, dependents


def _unknown_inputs(by_id, edges, ordered, cfg):
    missing, dependents = uncertainty_graph(by_id, edges, load_cfg=lambda: cfg)
    if ordered:
        incomplete = _incomplete_index_inputs(by_id, edges, missing, dependents)
        for op in ordered:
            if op["id"] in incomplete:
                # 索引和标志都依赖本次比较。撤销整个公式，再按普通规则传播给消费者。
                op["kind"], op["gaps"] = FORMULA_UNKNOWN, op.pop("source_gaps")
                del op["string_index"]
                missing.add(op["id"])
    _propagate(missing, dependents)
    for oid, op in by_id.items():
        if oid in missing and not op["gaps"]:
            op["gaps"].append("depends-on-unknown-value")
        for flag in op.get("preserved_flags", ()):
            if (oid, flag) in missing:
                op.pop(flag.lower() + "_out", None)
                op.setdefault("unknown_flags", []).append(flag)
        effect = op.get("call_effect")
        if not effect:
            continue
        lost = [r for r in effect.get("return_definitions", {}) if (oid, r) in missing]
        unknown_writes = "write_dependencies" in effect and (oid, "writes") in missing
        if not (lost or unknown_writes):
            continue
        # 同一个叶在不同调用点的证明独立。不能改写原 CPG 可重放的摘要，只改本调用点的副本。
        effect = op["call_effect"] = dict(effect, unknown_inputs=True)
        if lost:
            effect["unknown_returns"] = lost
            kept = [r for r in effect["return_definitions"] if r not in lost]
            if kept:
                effect["return_definitions"] = {r: effect["return_definitions"][r] for r in kept}
                if "return_dependencies" in effect:
                    effect["return_dependencies"] = {r: effect["return_dependencies"][r] for r in kept}
            else:
                effect.pop("return_definitions", None)
                effect.pop("return_dependencies", None)
        if unknown_writes:
            effect["unknown_memory_writes"] = True


def _flags_if_zero(op, reg, width):
    """假设扫描源为零，计算紧邻条件分支前可以确定的标志。只比较同一寄存器的低位。"""
    bits = op["width"]
    if bits not in (32, 64) or bits > width or op["gaps"]:
        return {}
    args = op["operands"]
    if op["kind"] in ZERO_FLAG_FROM_RESULT and op.get("result") and op["result"] == op["writes"].get(reg):
        return {"ZF": 1, "SF": 0}
    if op["kind"] == "test" and any(a.get("register") == reg for a in args):
        return {"ZF": 1, "SF": 0, "CF": 0, "OF": 0}
    if op["kind"] != "compare" or len(args) != 2 or args[0].get("register") != reg:
        return {}
    rhs = integer_immediate(args[1], op)
    # 由指令形态核验范围。CMPL 取低 32 位，CMPQ 已按 imm32 符号扩展。
    if rhs is None:
        return {}
    # Plan 9 CMP 按左减右置位。0 - 最小有符号值是唯一溢出情形。
    rhs %= 1 << bits
    return {"ZF": int(rhs == 0), "SF": (-rhs >> (bits - 1)) & 1,
            "CF": int(rhs != 0), "OF": int(rhs == 1 << (bits - 1))}


def _nonzero_edge(ops, edge, reg, width, difference=None):
    if len(ops) < 2:
        return False
    producer, branch = ops[-2:]
    # 若输入为零时恰好不能走此边，则沿该边执行扫描时可排除零。
    if difference is None:
        zero_flags = _flags_if_zero(producer, reg, width)
    else:
        # 异或的低位为零，两个源在这些位上相等。只可用不更宽的比较排除相等。
        if (producer["kind"] != "compare" or producer["gaps"] or producer["width"] not in (32, 64)
                or producer["width"] > width or len(producer["operands"]) != 2
                or {a.get("register") for a in producer["operands"]} != difference):
            return False
        zero_flags = {"ZF": 1, "SF": 0, "CF": 0, "OF": 0}
    return edge_excludes(producer, branch, edge, zero_flags)


def _mask_guards(scan, extract, parents, blocks):
    """提取通道最高位再扫描时，每条入边都要证明比较结果包含全一通道。"""
    bits = extract.get("source_lane_bits")
    if (not parents or not bits or extract["width"] // bits > scan["width"]
            or extract.get("result") != scan["src"] or extract.get("gaps")):
        return []
    vector = extract["operands"][0]["register"]
    reaching = set()
    guards = []
    for edge in parents:
        source = blocks[edge["from"]]
        if len(source) < 3:
            return []
        comparison, test, branch = source[-3:]
        # 仅比较的布尔通道有全零或全一的保证。一般向量非零不能推出提取的位非零。
        result = comparison.get("result")
        if (not result or not comparison.get("predicate") or comparison.get("lane_bits") != bits
                or comparison["kind"] != "packed-compare" or comparison["write_width"] != extract["width"]
                or comparison["operands"][-1].get("register") != vector
                or test["kind"] != "test" or test["gaps"] or test["width"] != extract["width"]
                or [a.get("register") for a in test["operands"]] != [vector, vector]
                or test.get("src") != result or test.get("src2") != result
                or not edge_excludes(test, branch, edge, {"ZF": 1})):
            return []
        reaching.add(result)
        guards.append(branch["id"])
    if reaching != set(extract["reads"].get(unit(vector), ())):
        return []
    return guards


def _zero_replacement(function, operations):
    """验证零输入时的确定覆盖。非零走直达边，零走常量复制边，两路仅在返回槽写回时合流。"""
    if len(operations) != 5 or not operations[0].get("result_requires_nonzero"):
        return
    scan, branch, fill, store, ret = operations
    width = scan["width"]
    if (not width or any(op["gaps"] or op.get("used_by_caller") or op.get("traps") for op in operations)
            or [op["kind"] for op in operations[1:]] != ["branch", "copy", "copy", "return"]
            or any(len(op["operands"]) != 2 or op["width"] != width or op["write_width"] != width
                   for op in (scan, fill, store))
            or ret["operands"] or frame_bytes(function) != 0 or not matches_arg_size(function, 2 * (width // 8))
            or not plain_entry(function)):
        return
    start, zero, join = scan["block"], fill["block"], store["block"]
    edges = function["edges"]
    if (start != function["entry"] or branch["block"] != start or ret["block"] != join
            or len({start, zero, join}) != 3 or len(edges) != 4 or any(e.get("unresolved_reason") for e in edges)
            or {(e["from"], e["kind"], e.get("to", "")) for e in edges} != {
                (start, "taken", join), (start, "fallthrough", zero), (zero, "next", join), (join, "return", "")}):
        return
    code = branch["opcode"][1:]
    if (condition_holds(code, {"ZF": 1}) is not False or condition_holds(code, {"ZF": 0}) is not True
            or branch.get("undefined_flag_inputs") or "ZF" not in scan["writes"]
            or branch["reads"] != {"ZF": [scan["writes"]["ZF"]]}):
        return
    source, dest = scan["operands"]
    reg = dest.get("register")
    output = store["operands"][1]
    if (reg not in GPRS or reg == "SP" or not fp_address(source) or offset(source) != 0
            or scan.get("memory") != "read" or access_width(scan, explicit=True) != width
            or store.get("memory") != "write" or access_width(store, explicit=True) != width
            or not fp_address(output) or offset(output) != width // 8
            or "memory" in fill or "constant" not in fill or fill["operands"][1].get("register") != reg
            or store["operands"][0].get("register") != reg
            or not scan.get("result") or not fill.get("result")
            or store["reads"].get(reg) != sorted([scan["result"], fill["result"]])):
        return
    scan.update(zero_branch=branch["id"], zero_write=fill["id"], merged_store=store["id"],
                merged_return=ret["id"], zero_value=fill["constant"])


def _retry_edges(function, operations):
    """标注比较交换失败的自回边及成功出口，计算表达式和数据来源由关系资产核对。"""
    path = retry_path(function)
    if (not path or not plain_entry(function) or frame_bytes(function) != 0
            or any(op["gaps"] or op.get("used_by_caller") or op.get("traps") for op in operations)):
        return
    entry, loop, done = path
    groups = defaultdict(list)
    for op in operations:
        groups[op["block"]].append(op)
    if not groups[entry] or not groups[done] or len(groups[loop]) < 2:
        return
    tail = groups[entry][-1]
    first, cas, branch = groups[loop][0], groups[loop][-2], groups[loop][-1]
    store, ret = groups[done][0], groups[done][-1]
    if (cas["kind"] != "compare-exchange" or branch["kind"] != "branch" or not cas.get("zf_out")
            or ret["kind"] != "return" or ret["operands"]
            or branch.get("undefined_flag_inputs") or branch["reads"] != {"ZF": [cas["zf_out"]]}):
        return
    code = branch["opcode"][1:]
    if condition_holds(code, {"ZF": 0}) is True and condition_holds(code, {"ZF": 1}) is False:
        cas.update(retry_input=tail["id"], retry_start=first["id"], retry_branch=branch["id"],
                   success_first=store["id"], success_return=ret["id"])


def _paired_bswap(prefix, xor, pair, width):
    """两个值经过相同宽度的字节翻转仍不相等。扫描不能截断异或的高位。"""
    if len(prefix) != 2 or xor["width"] != width or width != 64:
        return False
    results = {}
    for op in prefix:
        if (op["kind"] != "bswap" or op["width"] != width or op["write_width"] != width
                or op["gaps"] or len(op["operands"]) != 1 or not op.get("result")):
            return False
        reg = op["operands"][0].get("register")
        if reg not in pair or op["writes"].get(reg) != op["result"]:
            return False
        results[reg] = [op["result"]]
    return results.keys() == pair and xor["reads"] == results


def _proving_branches(op, blocks, incoming, entry):
    """回溯所有可达路径。只穿过保留源值的完整块，遇到环或未受保护的入口即放弃。"""
    reg = op["operands"][0].get("register")
    if reg not in GPRS or reg == "SP":
        return []
    block = op["block"]
    block_ops = blocks[block]
    width, difference = op["width"], None
    if block_ops[0] is not op:
        pos = next((i for i, item in enumerate(block_ops) if item is op), -1)
        if pos < 1:
            return []
        prefix, last = block_ops[:pos - 1], block_ops[pos - 1]
        if not prefix and last["kind"] == "extract-mask":
            return _mask_guards(op, last, incoming[block], blocks)
        if (last["kind"] == "xor" and last["width"] in (32, 64) and not last["gaps"]
                and last.get("result") == op["src"] and last["writes"].get(reg) == op["src"]
                and len(last["operands"]) == 2):
            difference = {a.get("register") for a in last["operands"]}
            if len(difference) != 2 or not difference <= GPRS - {"SP"}:
                return []
            if prefix and not _paired_bswap(prefix, last, difference, width):
                return []
            width = min(width, last["width"])
        elif any(reg in item["writes"] or item["gaps"] or item.get("traps")
                 or item["kind"] == "call" or item.get("call_effect") for item in block_ops[:pos]):
            return []

    # 显式后序遍历，合流后的共同前驱只核验一次。
    guards, done, active = {}, set(), set()
    work = [(block, False)]
    while work:
        current, finish = work.pop()
        if finish:
            active.remove(current)
            done.add(current)
            continue
        if current in done:
            continue
        if current == entry or current in active or not incoming[current]:
            return []
        active.add(current)
        work.append((current, True))
        for edge in incoming[current]:
            parent = edge["from"]
            ops = blocks[parent]
            if _nonzero_edge(ops, edge, reg, width, difference):
                guards[ops[-1]["id"]] = None
            elif (difference or edge["kind"] not in ("next", "jump", "taken", "fallthrough")
                  or any(reg in item["writes"] or item["gaps"] or item.get("traps")
                         or item["kind"] == "call" or item.get("call_effect") for item in ops)):
                return []
            else:
                work.append((parent, False))
    return list(guards)


def _division_guards(ops, constants):
    """高半全零时，被除数最多是 2^w-1。无符号除数非零、或有符号正除数至少为 2，商必能放入 w 位。"""
    local = {}
    for op in ops:
        if op["gaps"] or op["kind"] == "call" or op.get("call_effect"):
            local.clear()
            continue
        # 只接纳本块先前已证明的整寄存器定义和块内复制，不沿入口、合流或回边猜测常量。
        result = op.get("result")
        if result in constants and ("constant_result" in op or "constant" in op or op.get("src") in local):
            local[result] = constants[result]
        if not op.get("traps"):
            continue
        kind, width = op["kind"], op["width"]
        high, src = op["reads"].get("DX", ()), op.get("src")
        if (kind not in TRAPS or op["traps"] != TRAPS[kind] or width not in (32, 64)
                or op["write_width"] != width or len(high) != 1 or local.get(high[0]) != 0 or src not in local
                or len(op["operands"]) != 1 or op["operands"][0].get("register") not in GPRS):
            continue
        divisor = local[src] % (1 << width)
        if (kind == "div" and divisor) or (kind == "idiv" and 2 <= divisor < (1 << (width - 1))):
            op.pop("traps")


def _scan_guards(function, operations, constants):
    """只认同块常量或所有可达前驱分别证明的保护条件。"""
    scans, division_blocks = [], set()
    for op in operations:
        if op.get("traps") and function.get("edges"):
            division_blocks.add(op["block"])
        if not op.get("result_requires_nonzero"):
            continue
        if op.get("src_constant", 0) % (1 << op["width"]):
            op.pop("result_requires_nonzero")
        elif (not op["gaps"] and op["block"] != function["entry"] and op.get("src")
              and op["operands"] and op["operands"][0].get("kind") == "register"):
            scans.append(op)
    if not scans and not division_blocks:
        return
    blocks, incoming = defaultdict(list), defaultdict(list)
    for op in operations:
        blocks[op["block"]].append(op)
    for edge in function["edges"]:
        if edge["from"] in blocks:
            if edge.get("unresolved_reason") or edge["kind"] == "unresolved":
                return
            incoming[edge.get("to")].append(edge)
    for block in division_blocks:
        _division_guards(blocks[block], constants)
    for op in scans:
        if guards := _proving_branches(op, blocks, incoming, function["entry"]):
            op["nonzero_guards"] = guards
            op.pop("result_requires_nonzero")


def _ordered_indices(by_id, candidates):
    """核对模式和直接输入，暂定索引与标志公式，待依赖图复核全部来源。"""
    from effects import check_direct_effects

    ordered = []
    for ins in candidates:
        op = by_id[short(ins["id"])]
        mode = ORDERED_STRING_INDICES[ins["op"]].get(op.get("constant"))
        if not mode or op["kind"] != FORMULA_UNKNOWN or op.get("macro_id"):
            continue
        try:
            check_direct_effects(ins, "", formula_gap=True)
            control, second, _ = ins["operands"]
            if literal_immediate(control["raw"], grouped=True) != op["constant"]:
                continue
            if second["kind"] == "memory":
                base = second.get("base")
                text = "".join(second["raw"].split())
                suffix = f"({base})"
                if index := second.get("index"):
                    if not op.get("index"):
                        continue
                    suffix += f"({index}*{second['scale']})"
                if (base not in GPRS or not op.get("base") or not text.endswith(suffix)
                        or second.keys() - {"kind", "base", "offset", "raw", "index", "scale"}
                        or literal_immediate("$" + (text[:-len(suffix)] or "0")) != second.get("offset", 0)):
                    continue
            a, b = (_input(op, {"register": reg}) for reg in ("AX", "DX"))
            # 地址可由循环更新，所有前驱都要通过来源核对。长度和向量仍须唯一绑定。
            values = (a, b, op.get("src2"), op.get("src3"))
            if not all(v and v not in op.get("merged", ()) for v in values):
                continue
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
        op.update(kind="ordered-string-index", source_gaps=op["gaps"], gaps=[],
                  string_index=dict(mode, length_a=a, length_b=b))
        ordered.append(op)
    return ordered


def _incomplete_index_inputs(by_id, edges, missing, dependents):
    """沿稀疏别名边传播可能的写入，再沿数据边传播未证值，包含基址和下标。"""
    incomplete = missing.copy()
    aliases, dirty = defaultdict(set), set()
    for oid, op in by_id.items():
        if (op["kind"] == "call" or unknown_memory(op)
                or any("write" in m["access"] for m in op.get("accesses", ()))):
            dirty.add(oid)
        if op["write_width"] < VECTOR_SEGMENTS[0] and not VECTOR_UNITS.isdisjoint(op["writes"]):
            incomplete.add(oid)
    for edge in edges:
        src, dest = edge["from"], edge["to"]
        if edge["kind"] == "may_alias":
            aliases[src].add(dest)
        elif edge["kind"] == "reaching_def" and src != "entry":
            source, reg = by_id[src], edge["value"]
            # 32 位通用寄存器写入清零高位。条件结果仅影响对应寄存器，不影响已证标志。
            if (source["kind"] == "call" or reg not in source["writes"]
                    or source.get("result_requires_nonzero") and source["writes"][reg] == source.get("result")
                    or reg in GPRS and source["write_width"] < 32):
                incomplete.add((dest, reg) if preserves_vector_low(by_id[dest]) else dest)
    # 别名只传递可能的写入。未证地址上的纯读只影响该读的使用者，不污染后续独立读取。
    incomplete.update(_propagate(dirty, aliases))
    return _propagate(incomplete, dependents)


def _bind_push_slots(function, by_id):
    """正常返回后的逻辑槽位独立于物理 SP。只有独立寄存器压栈可以分开传播。"""
    from plan9_regions import verified_push_offsets

    blocks = {block["id"]: block for block in function["blocks"]}
    for site, offset in verified_push_offsets(function, blocks).items():
        op = by_id.get(short(site))
        if (op and op["kind"] == "push" and not op["gaps"] and op.get("store") and len(op["operands"]) == 1
                and op["operands"][0].get("register") in GPRS and op["operands"][0]["register"] != "SP"
                and access_bytes(op, BlockAddresses(), stack_delta=stack_change(op))):
            op["push_offset"] = offset


def lower(function, flow, edges):
    """输出可达操作与对应的数据/控制依赖。缺口沿定义使用边传播，别名边仅代表可能。"""
    entry = function["id"]
    operations, candidates, reads = [], [], []
    for block in function["blocks"]:
        if not block["reachable"]:
            continue
        for ins in block["instructions"]:
            if "roles" not in ins or "write_width_bits" not in ins:
                raise ValueError(f"{entry}: missing typed roles; rebuild with run.py or replay with analyze.py --cpg")
            operations.append(_operation(ins, block["id"], entry, flow))
            if ins["op"] in ORDERED_STRING_INDICES:
                candidates.append(ins)
            elif ins["op"] in CPU_REGISTER_READS:
                reads.append(ins)
    by_id = {op["id"]: op for op in operations}
    if not operations or len(by_id) != len(operations):
        raise ValueError(f"{entry}: missing reachable instructions or duplicate ids")
    for reg, definitions in function.get("caller_live_out", {}).items():
        for definition in definitions:
            op = by_id[short(definition)]
            op.setdefault("used_by_caller", []).append(op["writes"][reg])
    if len(reads) == 1 and len(function["blocks"]) > 1:
        from plan9_feature_query import refine_guarded_read
        refine_guarded_read(function, by_id, reads[0])
    ordered = ()
    if candidates and not function.get("possible_interior_entry") and not function.get("macro_incomplete"):
        ordered = _ordered_indices(by_id, candidates)
    if function.get("goarch") == "amd64" and any(op["kind"] == "push" for op in operations):
        _bind_push_slots(function, by_id)
    _unknown_inputs(by_id, edges, ordered, function.get("edges"))
    locked = any(op["kind"] in ("lock-prefix", "atomic-exchange") for op in operations)
    addresses = locked or (len(operations) == 4 and operations[-1]["kind"] == "return")
    _scalar_operands(function, operations, addresses=addresses)
    if locked:
        _retry_edges(function, operations)
    constants = _constants(operations)
    if not function.get("possible_interior_entry"):
        _zero_replacement(function, operations)
        _scan_guards(function, operations, constants)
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
