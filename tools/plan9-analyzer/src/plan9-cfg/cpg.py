"""从带类型的 Plan 9 汇编控制流与 Go 宿主 AST 构建可溯源的代码属性图（CPG）。"""

from collections import defaultdict, deque
from copy import deepcopy
from functools import partial
from pathlib import PurePosixPath
import re

from plan9_gc_safety import annotate_gc_pointer_writes
from plan9_calls import (
    check_stack_offsets, direct_symbol, forwards_call, frame_bytes, leaf_registers, local_transfer, mark_normal_returns,
    matches_target, memory_barrier, private_call_scope, direct_predecessors, eligible_frame, matches_arg_size,
    plain_entry, tail_result_source, resolved_exit, return_definitions, return_dependencies, unknown_clobber,
)
from plan9_isa import GO_REGISTER_ALIASES, ABI0_CALL, COUNTER_READS, CPU_REGISTER_READS, ORDERED_STRING_INDICES, FLAGS, FRAME_POINTER, LEAF_PRESERVED, MAX_RAW_BYTES, RAW_PADDING, TERMINAL_TRAPS, THREAD_LOCAL_LOAD, VECTOR_UNITS, literal_immediate, lookup, track_mxcsr, zero_frame_nosplit_target
from plan9_vnni import DIRECTIVE_BYTES, asm_text, consecutive, decode_raw, encoding_context, verified_instruction
from effects import effects, repeat_pairs, refine_tls_load


def reverse_postorder(entry, successors):
    """对有向图做非递归逆后序遍历，保证支配分析与数据流迭代收敛稳定。"""
    visited = {entry}
    order, stack = [], [(entry, iter(sorted(successors[entry])))]
    while stack:
        node, children = stack[-1]
        child = next(children, None)
        if child is None:
            order.append(node)
            stack.pop()
        elif child not in visited:
            visited.add(child)
            stack.append((child, iter(sorted(successors[child]))))
    return order[::-1]


def dominators(entry, successors, predecessors):
    """采用 Cooper-Harvey-Kennedy 算法求直接支配节点（反向图输入时即求后支配节点）。"""
    order = reverse_postorder(entry, successors)
    rank = {node: i for i, node in enumerate(order)}
    parent = {entry: entry}
    changed = True
    while changed:
        changed = False
        for node in order[1:]:
            incoming = [p for p in sorted(predecessors[node]) if p in parent]
            if not incoming:
                continue
            common = incoming[0]
            for p in incoming[1:]:
                while p != common:
                    if rank[p] > rank[common]:
                        p = parent[p]
                    else:
                        common = parent[common]
            if parent.get(node) != common:
                parent[node] = common
                changed = True
    return parent


def dominates(parent, ancestor, node):
    """沿直接支配树回溯判断 ancestor 是否支配 node。"""
    while node in parent:
        if node == ancestor:
            return True
        if parent[node] == node:
            break
        node = parent[node]
    return False


def natural_loops(succ, pred, entry):
    """基于支配回边识别函数内所有自然循环，返回 `{头块: (循环体块集合, 回边集合)}`。"""
    parent = dominators(entry, succ, pred)
    loops = {}
    for source in parent:
        for header in sorted(succ[source]):
            # 直接支配子节点不可能反过来支配父节点。自回边仍需保留。
            if source != header and parent.get(header) == source:
                continue
            if not dominates(parent, header, source):
                continue
            body, back = loops.setdefault(header, ({header}, set()))
            back.add((source, header))
            pending = [source]
            while pending:
                node = pending.pop()
                if node not in body:
                    body.add(node)
                    pending.extend(p for p in pred[node] if p in parent)
    return loops


def liveness(blocks, order, succ):
    """反向不动点迭代计算各可达基本块的 live-in 与 live-out 寄存器集合。"""
    uses, defs = {}, {}
    for name in order:
        use, define = set(), set()
        for ins in blocks[name]["instructions"]:
            use.update(set(ins["reads"]) - define)
            define.update(ins["writes"])
        uses[name], defs[name] = use, define
    return live_sets(order, succ, uses, defs)


def live_sets(order, succ, uses, defs):
    """对已求出先读和确定覆盖集合的基本块计算存活范围。"""
    live_in = {b: set() for b in order}
    live_out = {b: set() for b in order}
    changed = True
    while changed:
        changed = False
        for b in reversed(order):
            after = set().union(*(live_in[s] for s in succ[b] if s in live_in))
            before = uses[b] | (after - defs[b])
            if before != live_in[b] or after != live_out[b]:
                changed = True
                live_in[b], live_out[b] = before, after
    return live_in, live_out


def touches_memory(ins):
    """判断指令是否读写数据内存或构成排序屏障；预取只取地址不传数据，不计入内存到达定义。"""
    return memory_barrier(ins) or any(m["access"] != "prefetch" for m in ins["memory"])


def _flag_inputs(function, code, uses):
    """沿原样保留的标志逐位传递不确定性，只有真正消费该标志的指令才受影响。"""
    sources = [(i["id"], flag) for i in code for flag in i["undefined_flags"]]
    if frame_bytes(function):
        sources.extend((function["id"], f) for f in FLAGS)
    # 编译器插入的非零帧序言可能改变标志。沿回边也只处理每个标志一次。
    pending, seen = deque(sources), set(sources)
    while pending:
        src, flag = pending.popleft()
        for ins in uses.get((src, flag), ()):
            if flag not in ins.get("preserved_flags", ()):
                ins.setdefault("undefined_flag_inputs", []).append(flag)
                continue
            key = (ins["id"], flag)
            if key not in seen:
                seen.add(key)
                ins["undefined_flags"].append(flag)
                pending.append(key)
    for ins in code:
        if ins["undefined_flags"]:
            ins["undefined_flags"].sort()
        if "undefined_flag_inputs" in ins:
            ins["undefined_flag_inputs"] = sorted(set(ins["undefined_flag_inputs"]))


def reaching(function, order, blocks, pred, succ, edges, loops, returns=None, *, index_defs=True):
    """前向工作表迭代计算到达定义与稀疏内存别名边，并返回各循环头的循环携带值集合。

    不需要反查返回值时，可跳过定义索引。图边和标志依赖始终完整计算。
    """
    names = sorted({v for b in order for i in blocks[b]["instructions"] for v in i["reads"] + i["writes"]})
    if any(unknown_clobber(i) for b in order for i in blocks[b]["instructions"]):
        # 结构未知的指令和调用可能读写任意活跃单元，保守展开覆盖全集。仅公式未知的指令按已证读写参与。
        for b in order:
            for ins in blocks[b]["instructions"]:
                if unknown_clobber(ins):
                    ins["reads"] = sorted(set(names) | set(ins["reads"]))
                    clobbers = ins.get("call_effect", {}).get("may_write", names)
                    ins["writes"] = sorted(set(clobbers) | set(ins["writes"]))
    # 用单一 @memory 令牌按稀疏方式串联可能别名的访存，避免 O(N^2) 边爆炸。
    initial = dict.fromkeys([*names, "@memory"], frozenset([function["id"]]))
    outgoing = {}

    def merged(b):
        """合并基本块 b 全部前驱的出口到达定义状态。"""
        result = dict(initial) if b == function["entry"] else {}
        for p in sorted(pred[b]):
            for v, values in outgoing.get(p, {}).items():
                # 到达定义集不可变，单前驱和公共前缀可直接共享。
                if v not in result:
                    result[v] = values
                elif result[v] != values:
                    result[v] = result[v] | values
        return result

    def updated(ins, state):
        """应用单条指令的寄存器与内存写入到当前到达定义状态。"""
        for v in ins["writes"]:
            state[v] = frozenset([ins["id"]])
        if touches_memory(ins):
            state["@memory"] = frozenset([ins["id"]])

    queued = set(order)
    pending = deque(order)
    while pending:
        b = pending.popleft()
        queued.remove(b)
        state = merged(b)
        for ins in blocks[b]["instructions"]:
            updated(ins, state)
        if outgoing.get(b) != state:
            outgoing[b] = state
            for child in sorted(succ[b]):
                if child not in queued:
                    queued.add(child)
                    pending.append(child)
    flag_uses = defaultdict(list) if function.get("goarch") == "amd64" else None
    # 函数内的到达定义索引，供逐返回寄存器反查依赖；入口定义用函数 ID 表示。
    reaching_defs = {} if index_defs else None
    # 沿回边传入且定义位于循环体内的值记为循环携带变量；其余继承自入口的为循环不变量。
    owners = {i["id"]: b for b in order for i in blocks[b]["instructions"]}
    carried = {}
    for header, (body, back) in loops.items():
        carried[header] = {
            v
            for tail, _ in back
            for v, defs in outgoing[tail].items()
            if any(owners.get(d) in body for d in defs)
        }
    for b in order:
        state = merged(b)
        for ins in blocks[b]["instructions"]:
            keys = ins["reads"]
            if touches_memory(ins):
                keys = [*keys, "@memory"]
            for k in keys:
                defs = sorted(state.get(k, ()))
                if reaching_defs is not None:
                    reaching_defs[ins["id"], k] = tuple(defs)
                for d in defs:
                    if flag_uses is not None and k in FLAGS:
                        flag_uses[d, k].append(ins)
                    edges.append(
                        {
                            "kind": "may_alias" if k == "@memory" else "reaching_def",
                            "from": d,
                            "to": ins["id"],
                            "value": k,
                        }
                    )
            updated(ins, state)
    if flag_uses or returns is not None:
        code = [i for b in order for i in blocks[b]["instructions"]]
        if flag_uses:
            _flag_inputs(function, code, flag_uses)
        if returns is not None:
            returns.update(return_definitions(function, outgoing))
    return carried, reaching_defs


def control_edges(function, blocks, succ, pred, order, graph):
    """构建带虚拟出口的后支配树，为每个多分支基本块生成控制依赖边。"""
    end = "@exit"
    successors = defaultdict(set, {k: set(v) for k, v in succ.items()})
    predecessors = defaultdict(set, {k: set(v) for k, v in pred.items()})
    for e in function["edges"]:
        if not e.get("to") and e["kind"] != "call" and e["from"] in order:
            successors[e["from"]].add(end)
            predecessors[end].add(e["from"])
    post = dominators(end, predecessors, successors)
    for b in sorted(order):
        if len(successors[b]) < 2 or b not in post:
            continue
        branch = blocks[b]["instructions"][-1]["id"]
        for child in sorted(successors[b]):
            runner = child
            while runner in post and runner != post[b] and runner != end:
                graph.append(
                    {
                        "kind": "control_dependency",
                        "from": branch,
                        "to": function["id"] + "/" + runner,
                        "via": child,
                    }
                )
                if runner == post[runner]:
                    break
                runner = post[runner]


def region(
    function,
    blocks,
    kind,
    members,
    suffix,
    live_in,
    live_out,
    incoming,
    outgoing,
    carried=(),
    header=None,
    back=(),
):
    """汇总一组基本块（函数体、循环或单块）的入口/出口、活跃集、访存、缺口与行号范围。"""
    es = [e for b in sorted(members) for e in outgoing[b]]
    enters = [e for b in sorted(members) for e in incoming[b] if e["from"] not in members]
    if function["entry"] in members:
        enters.insert(0, {"kind": "entry", "from": None, "to": function["entry"]})
    exits = [e for e in es if e["from"] in members and e.get("to") not in members]
    code = [i for name in sorted(members) for i in blocks[name]["instructions"]]
    memory = [{"instruction": i["id"], **m} for i in code for m in i["memory"]]
    gaps = [{"instruction": i["id"], "reason": g} for i in code for g in i["gaps"]]
    gaps.extend(
        {"block": e["from"], "line": e["line"], "reason": e["unresolved_reason"]}
        for e in es
        if e["from"] in members and e.get("unresolved_reason")
    )
    return {
        "id": function["id"] + "/" + suffix,
        "kind": kind,
        "blocks": sorted(members),
        "instructions": [i["id"] for i in code],
        "entries": enters,
        "exits": exits,
        "live_in": sorted(set().union(*(live_in[e["to"]] for e in enters))),
        "live_out": sorted(set().union(*(live_out[e["from"]] for e in exits))),
        "loop_carried": sorted(carried),
        "memory": memory,
        "gaps": gaps,
        "header": header,
        "back_edges": [{"from": s, "to": h} for s, h in sorted(back)],
        "predicates": [i["id"] for i in code if i.get("flow") == "taken"],
        "source": {
            "file": function["file"],
            "first_line": min(i["line"] for i in code),
            "last_line": max(i["line"] for i in code),
        },
    }


# 只记录提取器 instruction 的源码字段。旧图里 BYTE 等伪指令的效果由新指令重新计算。
_DIRECTIVE_FIELDS = ("source_file", "line", "op", "args", "text", "id", "column", "operands", "macro_id", "raw_prev_id")


def _decode_raw_blocks(function):
    """只在函数内全部不透明边都能还原时提交拼接。未知前缀或跳转可能改变其余指令的边界。"""
    blocks = function["blocks"]
    by_source = defaultdict(list)
    targets = {function["entry"]}
    opaque = set()
    for edge in function["edges"]:
        if edge.get("to"):
            targets.add(edge["to"])
        if edge.get("unresolved_reason") == "opaque-control-flow":
            if edge["kind"] != "unresolved" or edge.get("opcode") not in DIRECTIVE_BYTES or edge.get("to"):
                return
            opaque.add(edge["from"])
        elif (edge.get("unresolved_reason") or edge["kind"] == "unresolved"
              or edge.get("target_kind") in {"indirect", "pc-relative"}):
            return
        by_source[edge["from"]].append(edge)
    if not opaque or function.get("macro_incomplete"):
        return

    normalized, new_edges, kinds = [], [], set()
    i = 0
    while i < len(blocks):
        first = blocks[i]
        if first["id"] not in opaque:
            if first["instructions"][-1]["op"] in {"BYTE", "LONG", "WORD", "DWORD", "QUAD"}:
                return
            normalized.append(first)
            new_edges.extend(by_source[first["id"]])
            i += 1
            continue
        parts = []
        for j in range(i, min(i + MAX_RAW_BYTES, len(blocks))):
            child = blocks[j]
            if j > i and (child["labels"] or child["id"] in targets or len(child["instructions"]) != 1):
                return
            raw = child["instructions"][-1]
            outgoing = by_source[child["id"]]
            if (child["id"] not in opaque or len(outgoing) != 1 or outgoing[0]["opcode"] != raw["op"]
                    or not raw.get("operands")):
                return
            parts.append(raw)
            decoded = decode_raw(parts)
            if decoded:
                if not consecutive(parts):
                    return
                break
        else:
            return
        # 仅对独立填充恢复空操作，禁止把前后缀未知的混合流部分改写。
        kinds.add(decoded["op"] in RAW_PADDING)
        if len(kinds) > 1:
            return
        parts = [{key: p[key] for key in _DIRECTIVE_FIELDS if key in p} for p in parts]
        original = parts[0]
        instruction = {
            **original, **decoded,
            "text": asm_text(decoded),
            "encoding_evidence": parts,
        }
        instruction.pop("raw_prev_id", None)
        normalized.append({**first, "end_line": blocks[j]["end_line"],
                           "instructions": [*first["instructions"][:-1], instruction]})
        continuation = {"kind": "next", "from": first["id"], "to": "", "line": original["line"]}
        if j + 1 < len(blocks):
            continuation.update(to=blocks[j + 1]["id"], target_line=blocks[j + 1]["start_line"])
        else:
            continuation["unresolved_reason"] = "no-in-function-successor"
        new_edges.append(continuation)
        i = j + 1
    function["blocks"], function["edges"] = normalized, new_edges


def _raw_exclusions(functions, data_refs):
    """显式偏移、取得代码地址或 DATA 引用均不足以证明只从函数入口执行。"""
    offsets = set(data_refs)
    for fn in functions:
        for block in fn["blocks"]:
            for ins in block["instructions"]:
                for arg in ins.get("operands") or []:
                    sym = arg.get("symbol") or {}
                    if sym.get("pseudo") != "SB":
                        continue
                    if arg.get("offset") or sym.get("offset") or arg.get("kind") == "immediate":
                        offsets.add(sym.get("name"))
                    elif fn.get("goarch") == "amd64" and len(ins["operands"]) > 1:
                        rule = lookup(ins["op"], ins["operands"])
                        if rule and rule.operation == "address":
                            offsets.add(sym.get("name"))
    return {fn["id"] for fn in functions
            if ((fn.get("symbol") or {}).get("name") or fn["name"].lstrip("·")) in offsets}


def _decode_raw_functions(functions, data_refs=(), excluded=None):
    candidates = [f for f in functions if f["goarch"] == "amd64"
                  and any(e.get("unresolved_reason") == "opaque-control-flow" for e in f["edges"])]
    if candidates:
        if excluded is None:
            excluded = _raw_exclusions(functions, data_refs)
        for fn in candidates:
            if fn["id"] not in excluded:
                _decode_raw_blocks(fn)
    return excluded


def _location(function, item):
    """file 标记构建入口，模板中的行号由 source_file 定位。"""
    loc = {"file": function["file"], "line": item["line"]}
    if item.get("source_file"):
        loc["source_file"] = item["source_file"]
    return loc


def _emit_encoding(function, ins, nodes, edges):
    for part in ins["encoding_evidence"]:
        raw_id = part["id"] + "/encoding"
        nodes.append({
            "id": raw_id, "kind": "encoding", **_location(function, part),
            "column": part.get("column", 0), "op": part["op"], "args": list(part["args"]),
        })
        edges.append({"kind": "encoded_by", "from": ins["id"], "to": raw_id})


def _check_indirect_call(ins, outgoing):
    """只接受 SDK 分词后的单个同包 SB 槽。旧版 opaque 不凭原文补证据。"""
    operands = ins["operands"]
    site = outgoing[0] if outgoing else {}
    if not any("indirect" in arg for arg in operands):
        if ins["op"] != ABI0_CALL or not any(arg.get("symbol") for arg in operands):
            return
        # 任一来源还保留星号时，不得按直接调用收窄破坏集合。
        text = ins.get("text")
        spelling = [arg.get("raw") for arg in operands] + [site.get("target")]
        spelling.extend(ins.get("args") or ())
        if isinstance(text, str):
            spelling.append(text.removeprefix(ABI0_CALL))
        if not any(isinstance(item, str) and item.lstrip().startswith("*") for item in spelling):
            return
    arg = operands[0]
    symbol = arg.get("symbol")
    name = symbol.get("name") if isinstance(symbol, dict) else None
    raw = arg.get("raw")
    if (ins["op"] != ABI0_CALL or len(operands) != 1 or arg.get("indirect") is not True
            or arg.get("kind") != "memory" or set(arg) != {"kind", "indirect", "raw", "symbol"}
            or not isinstance(name, str) or not name.isascii() or not name.isidentifier()
            or symbol != {"name": name, "linkage": "package", "pseudo": "SB"}
            or raw != f"* ·{name} ( SB )" or ins.get("args") != [raw] or ins.get("text") != asm_text(ins)
            or len(outgoing) != 2 or site["kind"] != "call" or outgoing[1]["kind"] != "next"
            or site.get("opcode") != ABI0_CALL or site.get("line") != ins["line"]
            or site.get("to") or site.get("target_line") or site.get("target") != raw
            or site.get("target_kind") != "indirect" or site.get("unresolved_reason") != "indirect-target"):
        raise ValueError(f"line {ins['line']}: inconsistent indirect CALL evidence; extract the CPG again")


def _emit_block_nodes(function, blocks, by_source, reached, nodes, edges, syntax_nodes, entry_sensitive):
    """将函数的所有基本块、标签、指令、操作数与访存访问边写入属性图。"""
    base = function["id"]
    for name, b in blocks.items():
        bid = base + "/" + name
        b["reachable"] = name in reached
        nodes.append({"id": bid, "kind": "basic_block", "labels": b["labels"]})
        edges.append({"kind": "contains", "from": base, "to": bid})
        for n, label in enumerate(b["labels"]):
            lid = f"{bid}/label{n}"
            nodes.append({"kind": "label", "id": lid, "name": label})
            edges.append({"kind": "contains", "from": bid, "to": lid})
        pairs = repeat_pairs(b["instructions"]) if function["goarch"] == "amd64" else {}
        for pos, ins in enumerate(b["instructions"]):
            if "operands" not in ins or "id" not in ins or "line" not in ins:
                raise ValueError("extractor has no typed assembly AST; rebuild the current plan9-cfg helper")
            is_last = pos + 1 == len(b["instructions"])
            flow = by_source[name][0]["kind"] if is_last and by_source[name] else ""
            ins["flow"] = flow
            if function["goarch"] == "amd64" and (ins["op"] == ABI0_CALL or flow in ("call", "jump")):
                _check_indirect_call(ins, by_source[name] if is_last else ())
            ins.pop("call_effect", None)
            effects(ins, function["goarch"], flow, pairs.get(pos))
            if (flow == "trap" and function["goarch"] == "amd64" and ins["op"] in TERMINAL_TRAPS
                    and ins.get("operation") == "opaque"
                    and ins["gaps"] == ["unmodelled-instruction-effects:" + ins["op"]]
                    and not function.get("macro_incomplete") and "encoding_evidence" not in ins
                    and resolved_exit(by_source[name], b, flow)):
                ins.update(operation="terminal-trap", traps=list(TERMINAL_TRAPS[ins["op"]]), gaps=[])
            if function["goarch"] == "amd64" and b["reachable"] and (
                    ins.get("operation") == "call" or ins.get("result_requires_nonzero")
                    or ins.get("traps") and ins["width_bits"] in (32, 64)
                    or ins.get("operation") == "not" and ins["width_bits"] == 64
                    or ins["gaps"] and (ins["op"] in CPU_REGISTER_READS or ins["op"] in COUNTER_READS
                                        or ins["op"] in ORDERED_STRING_INDICES
                                        or THREAD_LOCAL_LOAD["register"] in ins["reads"])
                    or FRAME_POINTER in ins["reads"] and any(
                        v["address"].get("base") == FRAME_POINTER for v in ins["memory"])
                    or "SP" in ins["writes"] and ins.get("operation") == "copy"
                    or ins.get("operation") == "address" and (
                        "SP" in ins["reads"] or (ins["operands"][0].get("symbol") or {}).get("pseudo") == "SB")
                    or "SP" in ins["reads"] and any(
                        v["address"].get("index") or (
                            v["address"].get("base") == "SP" and v["access"] == "read"
                            and v.get("width_bits") == 64 and ins.get("operation") == "copy")
                        for v in ins["memory"])):
                entry_sensitive[base] = function
            if "encoding_evidence" in ins:
                _emit_encoding(function, ins, nodes, edges)
            # 分析按块内指令顺序和函数 CFG 查询后继。编码证据、调用和数据流仍须保留。
            if not syntax_nodes:
                continue
            nodes.append({
                "kind": "instruction", "id": ins["id"], **_location(function, ins),
                "column": ins.get("column", 0), "op": ins["op"],
                **({"macro_id": ins["macro_id"]} if ins.get("macro_id") else {}),
            })
            edges.append({"kind": "contains", "from": bid, "to": ins["id"]})
            if pos:
                edges.append(
                    {"kind": "cfg_instruction", "from": b["instructions"][pos - 1]["id"], "to": ins["id"]}
                )
            for idx, operand in enumerate(ins["operands"]):
                oid = f"{ins['id']}/o{idx}"
                nodes.append({"kind": "operand", "id": oid, "syntax": operand})
                edges.append({"kind": "contains", "from": ins["id"], "to": oid, "ordinal": idx})
            for index, m in enumerate(ins["memory"]):
                if m["operand"] is None:
                    # 隐式栈访存独立成点，不改写原操作数列表，重放仍能按原形态查表。
                    oid = f"{ins['id']}/implicit{index}"
                    nodes.append({"kind": "operand", "id": oid, "syntax": m["address"], "implicit": True})
                    edges.append({"kind": "contains", "from": ins["id"], "to": oid, "implicit": True})
                else:
                    oid = f"{ins['id']}/o{m['operand']}"
                edges.append({
                    "kind": "memory_access", "from": ins["id"], "to": oid,
                    "access": m["access"], "width_bits": m["width_bits"],
                })


def _build_loop_regions(function, blocks, loops, live_in, live_out, incoming, by_source, carried, edges):
    """为每个自然循环构造区域对象、loop_domain 摘要以及循环携带边。"""
    base = function["id"]
    regions = function["regions"]
    for header, (body, back) in sorted(loops.items()):
        r = region(
            function, blocks, "loop", body, "loop-" + header,
            live_in, live_out, incoming, by_source,
            carried[header] & (live_in[header] | {"@memory"}), header, back,
        )
        latches = {source for source, _ in back}
        r["loop_domain"] = {
            "latches": sorted(latches),
            "conditions": [blocks[name]["instructions"][-1]["id"] for name in sorted(latches | {header})],
            "induction_updates": [
                i["id"]
                for b in sorted(body)
                for i in blocks[b]["instructions"]
                if set(i["writes"]) & set(r["loop_carried"])
                and i["op"].startswith(("INC", "DEC", "ADD", "SUB", "LEA", "LOOP"))
            ],
            "exit_paths": [
                {"from": e["from"], "to": e.get("to"), "kind": e["kind"], "at_latch": e["from"] in latches}
                for e in r["exits"]
            ],
            "continuations_to_check_for_tail": sorted({e["to"] for e in r["exits"] if e.get("to")}),
        }
        regions.append(r)
        for tail, head in sorted(back):
            for value in r["loop_carried"]:
                edges.append({
                    "kind": "loop_carried",
                    "from": base + "/" + tail,
                    "to": base + "/" + head,
                    "value": value,
                })


def _prepare_function(function, graph, inactive, syntax_nodes, entry_sensitive):
    """先构建所有函数的可达控制流与指令角色，已知调用效果后再求到达定义。"""
    function.pop("caller_live_out", None)
    function.pop("tail_result", None)
    function.pop("possible_interior_entry", None)
    nodes, edges = graph["nodes"], graph["edges"]
    base = function["id"]
    nodes.append({"id": base, "kind": "asm_text", **_location(function, function)})
    blocks = {b["id"]: b for b in function["blocks"]}
    succ, pred = defaultdict(set), defaultdict(set)
    by_source, incoming = defaultdict(list), defaultdict(list)
    for e in function["edges"]:
        by_source[e["from"]].append(e)
        if e.get("to"):
            incoming[e["to"]].append(e)
            succ[e["from"]].add(e["to"])
            pred[e["to"]].add(e["from"])
            edges.append({
                "kind": "cfg",
                "from": base + "/" + e["from"],
                "to": base + "/" + e["to"],
                "transfer": e["kind"],
            })
    # 显式保留构建是否生效：被构建标签排除的汇编留在图里供核对，但没有可达块，也不参与分析。
    function["build_active"] = not inactive
    if inactive:
        function["inactive_reason"] = "assembly file excluded by the build constraints of this analysis"
    order = [] if inactive else reverse_postorder(function["entry"], succ)
    reached = set(order)
    function["reachable_blocks"] = sorted(reached)
    _emit_block_nodes(function, blocks, by_source, reached, nodes, edges, syntax_nodes, entry_sensitive)

    function["regions"] = []
    if not order:
        return
    for e in function["edges"]:
        if e.get("to"):
            # 两端都必须有指令，即使不导出指令级后继边也检查端点。
            src = blocks[e["from"]]["instructions"][-1]["id"]
            dst = blocks[e["to"]]["instructions"][0]["id"]
            if syntax_nodes:
                edges.append({"kind": "cfg_instruction", "from": src, "to": dst, "transfer": e["kind"]})
    if function["goarch"] == "amd64":
        track_mxcsr(i for b in order for i in blocks[b]["instructions"])
    check_stack_offsets(function, blocks, succ, reached)
    mark_normal_returns(function, blocks, by_source, reached)
    return partial(_dataflow, function, blocks, order, succ, pred, incoming, by_source, edges)


def _dataflow(function, blocks, order, succ, pred, incoming, by_source, edges, returns):
    reached = set(order)
    loops = natural_loops(succ, pred, function["entry"])
    outputs = returns.get(function["id"])
    carried, reaching_defs = reaching(function, order, blocks, pred, succ, edges, loops, outputs,
                                      index_defs=outputs is not None)
    live_in, live_out = liveness(blocks, order, succ)
    control = []
    control_edges(function, blocks, succ, pred, reached, control)
    edges.extend(control)
    if outputs is not None:
        # 结果或控制流依赖未定义值时，只撤回受影响的返回定义；其余寄存器带上各自的输入依赖。
        dependencies = defaultdict(list)
        for edge in control:
            dependencies[edge["to"].rsplit("/", 1)[-1]].append(edge["from"])
        return_dependencies(function, blocks, order, reaching_defs, dependencies, outputs)
    function["regions"].append(
        region(function, blocks, "function", reached, "body", live_in, live_out, incoming, by_source)
    )
    _build_loop_regions(function, blocks, loops, live_in, live_out, incoming, by_source, carried, edges)
    for b in order:
        function["regions"].append(
            region(function, blocks, "block", {b}, "region-" + b, live_in, live_out, incoming, by_source)
        )


def module_packages(proof):
    """仅用已证实的模块和目录建立精确索引，避免把空路径段拼成已有包。"""
    if not isinstance(proof, dict) or not isinstance(proof.get("path"), str) or not proof["path"]:
        return {}
    module, dirs, digest = proof["path"], proof.get("packages"), proof.get("sha256")
    if (not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= set("0123456789abcdef")
            or not isinstance(dirs, list) or len(dirs) < 2 or not all(isinstance(p, str) and p for p in dirs)
            or sorted(set(dirs)) != dirs
            or any(seg in ("", "vendor") or seg.startswith(".") for p in dirs if p != "." for seg in p.split("/"))):
        return {}
    return {module if p == "." else f"{module}/{p}": p for p in dirs}


def _check_symbol_spelling(symbol, spellings, line, *, module):
    """包路径的增删都会改变绑定。声明对应 TEXT 原文，调用对应各份目标原文。"""
    if symbol.get("pseudo") != "SB":
        return
    package = symbol.get("package", "")
    expected = f"{package}·{symbol.get('name', '')}"
    for raw in spellings:
        if not isinstance(raw, str) or "·" not in raw and not (module and package):
            continue
        if raw.startswith("·") and not module:
            continue
        # 符号后的 ABI 选择器、静态标记和偏移是独立的词法单元。
        if not raw.startswith(expected) or raw[len(expected):].lstrip()[:1] not in ("(", "<", "+", "-"):
            raise ValueError(f"line {line}: inconsistent qualified symbol; extract the CPG again")


def _resolved_transfers(graph):
    """按符号、作用域、ABI 和构建条件解析直接调用及跳转。"""
    functions = graph["functions"]
    proof = graph.get("module_proof")
    packages = module_packages(proof)
    if packages and graph.get("module") != proof["path"]:
        packages = {}
    owners = set(packages.values())
    index = defaultdict(list)
    for f in functions:
        if f.get("reachable_blocks"):
            dirname = str(PurePosixPath(f["file"]).parent)
            if f["goarch"] == "amd64" and dirname in owners:
                prefix = f"{f['goarch']}:{f['file']}:"
                if not f["id"].startswith(prefix) or f["symbol"].get("name") != f["name"]:
                    raise ValueError("inconsistent module definition; extract the CPG again")
                _check_symbol_spelling(f["symbol"], (f["id"][len(prefix):],), f["line"], module=True)
            key = (f["goarch"], dirname, f["name"], f["symbol"].get("abi", ""))
            index[key].append(f)
    for f in functions:
        blocks = {b["id"]: b for b in f["blocks"]}
        continuations = defaultdict(list)
        for e in f["edges"]:
            if e["kind"] == "next" and e.get("to"):
                continuations[e["from"]].append(blocks[e["to"]]["instructions"][0]["id"])
        for e in f["edges"]:
            if e.get("target_kind") != "symbol" or e.get("unresolved_reason") or e["from"] not in f["reachable_blocks"]:
                continue
            ins = blocks[e["from"]]["instructions"][-1]
            target = ins["operands"][-1].get("symbol", {})
            dirname = str(PurePosixPath(f["file"]).parent)
            if f["goarch"] == "amd64":
                spelling = (ins["operands"][-1].get("raw"), e.get("target"), *(ins.get("args") or ()))
                _check_symbol_spelling(target, spelling, ins["line"], module=dirname in owners)
            if target.get("package"):
                package = target["package"].replace("∕", "/")
                if f["goarch"] == "amd64":
                    package = package.replace("·", ".")
                    if (target.get("static") or dirname not in owners or package not in packages
                            or e["kind"] not in ("call", "jump") or target.get("linkage") != "package"):
                        continue
                    dirname = packages[package]
                else:
                    module = graph.get("module", "")
                    if not module or (package != module and not package.startswith(module + "/")):
                        continue
                    dirname = package[len(module) :].strip("/") or "."
            key = (f["goarch"], dirname, target.get("name", ""), target.get("abi", ""))
            candidates = [
                c
                for c in index[key]
                if matches_target(c, target)
                and (not target.get("static") or c["file"] == f["file"])
            ]
            if (len(candidates) != 1 or target.get("offset")
                    or f["goarch"] == "amd64" and not direct_symbol(ins)):
                ins["call_resolution"] = "ambiguous-or-external"
                continue
            callee = candidates[0]
            ins["callee"] = callee["id"]
            call = e["kind"] == "call"
            graph["edges"].append({
                "kind": "direct_call" if call else "direct_transfer",
                "from": ins["id"], "to": callee["id"],
            })
            yield f, ins, callee, continuations[e["from"]] if call else None


def _bind_tail_results(graph, resolved, excluded):
    """收集同文件私有 TEXT 的全部引用。任一未知入口都不能沿用其他入口的结果槽。"""
    if graph.get("partial_assembly_scope") or graph.get("status") != "complete" or graph.get("host_diagnostics"):
        return
    targets = {(t["file"], t["name"]): t for _, _, t, after in resolved
               if after is None and t["symbol"].get("static") and t.get("private_text_count")}
    if not targets:
        return
    functions = graph["functions"]
    if excluded is None:
        excluded = _raw_exclusions(functions, graph.get("data_symbol_references") or ())
    hosts, units, refs = defaultdict(list), defaultdict(list), defaultdict(list)
    for host in graph["go_hosts"]:
        for fid in host.get("assembly", ()):
            hosts[fid].append(host)
    files = {file for file, _ in targets}
    for fn in functions:
        file = fn["file"]
        if file not in files:
            continue
        units[file].append(fn)
        for block in fn["blocks"]:
            for ins in block["instructions"]:
                for arg in ins["operands"]:
                    sym = arg.get("symbol") or {}
                    key = (file, sym.get("name"))
                    if sym.get("pseudo") == "SB" and key in targets:
                        refs[key].append((fn, ins))
    for key, target in targets.items():
        unit, fid = units[target["file"]], target["id"]
        count = target["private_text_count"]
        if (type(count) is not int or count != len(unit) or fid in excluded or fid in hosts
                or eligible_frame(target) != 0 or not plain_entry(target, kernel=True)
                or not matches_arg_size(target, 0) or not refs[key]
                or any(f.get("macro_incomplete") or f.get("build_active") is False for f in unit)):
            continue
        blocks = {b["id"]: b for b in target["blocks"]}
        preds = direct_predecessors(target, blocks, conditional_only=False)
        if (not preds or preds[target["entry"]] or any(
                i["gaps"] or i["operation"] == "call" or i.get("encoding_evidence") or "SP" in i["writes"]
                for b in blocks.values() for i in b["instructions"])):
            continue
        sources = []
        for fn, jump in refs[key]:
            bindings = hosts.get(fn["id"], ())
            if (fn["id"] in excluded or jump.get("callee") != fid or len(bindings) != 1
                    or not (source := tail_result_source(fn, bindings[0], jump))):
                break
            reg, slot = source
            if sources and (reg != register or slot["width_bits"] != sources[0]["width_bits"]):
                break
            register = reg
            sources.append(slot)
        else:
            target["tail_result"] = {"kind": "tail-result", "register": register, "sources": sources}


def connect_calls(graph, excluded=None):
    """保留直接目标的证据。无帧单跳入口可使用最终叶函数的返回值，不展开调用链。"""
    resolved = list(_resolved_transfers(graph))
    _bind_tail_results(graph, resolved, excluded)
    forwards = {f["id"]: target for f, ins, target, after in resolved
                if after is None and forwards_call(f, ins)}
    # 每个函数只检查一次。转发、非私有重定位和不完整证据均不收窄改写集合。
    scopes = {}
    def scope(fn):
        if fn["id"] not in scopes:
            scopes[fn["id"]] = private_call_scope(fn)
        return scopes[fn["id"]]

    # 仅完整图可排除其他 TEXT、DATA 取得中间地址的情形。复用建图时已有的引用扫描。
    infer = excluded is not None and not graph.get("partial_assembly_scope") and zero_frame_nosplit_target(graph)
    linked, leaves, exits = [], {}, {}
    for caller, ins, target, after in resolved:
        callee = target
        if after is not None:
            if "call_effect" in ins and local_transfer(caller, ins) and target is not caller:
                end = forwards.get(target["id"], target)
                direct = infer and target is end and end["id"] not in excluded
                key = end["id"], direct
                if key not in leaves:
                    leaves[key] = leaf_registers(end, infer_leaf=direct)
                if end is not caller and leaves[key] is not None:
                    callee = end
                    clobbers, reads = leaves[key]
                    if target is end and scope(caller) is not None and (written := scope(end)) is not None:
                        clobbers = sorted(set(clobbers) - (LEAF_PRESERVED - written))
                    ins["reads"] = sorted(reads.union(ins["reads"]))
                    ins["call_effect"].update(callee=callee["id"], may_write=clobbers)
                    if target is not end:
                        ins["call_effect"]["via"] = target["id"]
            if callee["id"] not in exits:
                returning = {e["from"] for e in callee["edges"] if e["kind"] == "return"}
                exits[callee["id"]] = [b["instructions"][-1]["id"] for b in callee["blocks"]
                                       if b["id"] in returning and b["reachable"]]
            for source in exits[callee["id"]]:
                for nxt in after:
                    graph["edges"].append({
                        "kind": "returns_to", "from": source, "to": nxt, "callsite": ins["id"],
                    })
        linked.append((ins, callee))
    return linked


def _observed_outputs(functions, linked, returns, edges):
    """传播调用者可能观察的值。此处不推断跳转透明性，也不缩小任何调用的改写范围。"""
    targets = {ins["id"]: target["id"] for ins, target in linked}
    observed, inputs = defaultdict(set), defaultdict(set)
    parents, calls, transfers = defaultdict(set), defaultdict(set), defaultdict(dict)
    for fn in functions:
        fn.pop("transfer_live_in", None)
        if fn["goarch"] != "amd64" or not fn.get("regions"):
            continue
        fid, scope = fn["id"], fn["regions"][0]
        inputs[fid].update(VECTOR_UNITS.intersection(scope["live_in"]))
        ends = {b["id"]: b["instructions"][-1] for b in fn["blocks"] if b["reachable"]}
        for edge in scope["exits"]:
            ins = ends[edge["from"]]
            if edge["kind"] == "trap" or (edge["kind"] == "return" and not ins["operands"]
                                          and not edge.get("unresolved_reason")):
                continue
            target = None if edge.get("unresolved_reason") else targets.get(ins["id"])
            if target:
                parents[target].add(fid)
            else:
                inputs[fid].update(VECTOR_UNITS)
            if edge["kind"] == "call" and target:
                calls[fid].add(target)
            else:
                transfers[fid][ins["id"]] = target
        # 缺失后继边的旧图不能证明本块的结果无使用者。
        for missing in sorted(ends.keys() - {e["from"] for e in fn["edges"]}):
            inputs[fid].update(VECTOR_UNITS)
            transfers[fid][ends[missing]["id"]] = None

    # 传入向量可能由多层调用或尾跳的最终目标读取。不可解析的出口保守观察全部向量。
    def propagate(values, successors):
        queue = deque((f, r) for f, regs in values.items() for r in regs)
        while queue:
            fid, reg = queue.popleft()
            for target in successors(fid, reg):
                if target and reg not in values[target]:
                    values[target].add(reg)
                    queue.append((target, reg))

    propagate(inputs, lambda f, r: parents.get(f, ()))
    for edge in edges:
        if edge["kind"] == "reaching_def" and edge["from"] in targets:
            observed[targets[edge["from"]]].add(edge["value"])
    for fid, sites in transfers.items():
        used = set()
        for target in sites.values():
            used.update(inputs[target] if target else VECTOR_UNITS)
        for child in calls.get(fid, ()):
            observed[child].update(used)

    def consumers(fid, reg):
        yield from transfers.get(fid, {}).values()
        possible = returns.get(fid, {}).get("possible", {})
        for source in possible.get(reg, ()):
            yield targets.get(source)
        if reg in VECTOR_UNITS and (reg not in possible or fid in transfers):
            # 无显式读写的中间包装也能传递高位，局部到达定义可能根本没有该寄存器。
            yield from calls.get(fid, ())

    propagate(observed, consumers)
    for fn in functions:
        fid = fn["id"]
        if fid in transfers:
            forwarded = VECTOR_UNITS.intersection(observed[fid])
            fn["transfer_live_in"] = {
                "/".join(event.rsplit("/", 2)[-2:]):
                    sorted(inputs[target] | forwarded if target else VECTOR_UNITS)
                for event, target in transfers[fid].items()
            }
    return observed


def _call_summaries(linked, returns, edges, functions):
    """只在全部函数完成活跃性计算后发布摘要，每个目标求一次。"""
    summaries = {}
    observed = _observed_outputs(functions, linked, returns, edges)
    for ins, callee in linked:
        if callee["id"] not in summaries:
            scope = callee["regions"][0]
            possible = returns.get(callee["id"], {}).get("possible", {})
            live = {r: possible[r] for r in sorted(observed[callee["id"]]) if r in possible}
            if live:
                callee["caller_live_out"] = live
            summaries[callee["id"]] = {
                "inputs": scope["live_in"],
                "outputs": sorted({
                    v
                    for b in callee["blocks"]
                    if b["reachable"]
                    for i in b["instructions"]
                    for v in i["writes"]
                }),
                "memory": [m["instruction"] for m in scope["memory"]],
                "memory_accesses": sorted({m["access"] for m in scope["memory"] if m["access"] != "prefetch"}),
                "gaps": scope["gaps"],
            }
        ins["callee_summary"] = summaries[callee["id"]]
        effect = ins.get("call_effect", {})
        record = returns.get(callee["id"], {})
        definite = record.get("definite")
        if effect.get("callee"):
            effect["memory_accesses"] = ins["callee_summary"]["memory_accesses"]
            if record:
                # 无寄存器返回的叶也发布入口摘要：调用写入的地址、数据和控制条件经 inputs
                # 连接调用点的未决输入，否则 unknown_memory_writes 漏标，后续读回被误证。
                effect["inputs"] = ins["callee_summary"]["inputs"]
            if definite:
                effect.update(return_definitions=definite, return_dependencies=record["dependencies"])
            # 被调方内部的未定义标志或条件结果、内存写入的地址/数据/控制依赖，对所有调用点相同。
            if "unproven" in record:
                effect["unproven_returns"] = record["unproven"]
            if "write_dependencies" in record:
                effect["write_dependencies"] = record["write_dependencies"]
            if record.get("exhausted"):
                effect["dependency_budget_exhausted"] = True


def _package_text_id(fn, name, abi):
    """匹配提取器保留的 TEXT 原文。单个偏移字面量还须与已折叠的零值一致。"""
    prefix = f'{fn["goarch"]}:{fn["file"]}:·{name}' + (f"<{abi}>" if abi else "")
    ident = fn["id"]
    if not ident.startswith(prefix) or not ident.endswith("(SB)"):
        return False
    offset = ident[len(prefix):-4]
    # 复合表达式由 Go 提取器折叠，重放不再引入另一套求值器。
    return not offset or (offset[0] in "+-" and len(offset) > 1
                          and literal_immediate("$" + offset, grouped=True) in (None, 0))


def check_host_bindings(functions, hosts, package_uses=()):
    """复核图内声明及 Go 引用，单函数导出的图外目标仍留待完整图验证。"""
    if not hosts and not package_uses:
        return
    entries = {fn["id"]: fn for fn in functions if "id" in fn}
    declared = defaultdict(list)
    for host in hosts:
        for ident in host.get("assembly", ()):
            fn = entries.get(ident)
            if fn is None:
                continue
            name = host.get("name")
            sym = fn.get("symbol") or {}
            if (host.get("role") != "declaration" or host.get("receiver") or not name or name != fn.get("name")
                    or host.get("goarch") != fn["goarch"] or not host.get("file")
                    or host["file"].endswith("_test.go")
                    or PurePosixPath(host["file"]).parent != PurePosixPath(fn["file"]).parent
                    or sym.get("pseudo") != "SB" or sym.get("abi", "") not in ("", "ABI0")
                    or not matches_target(fn, {"name": name, "linkage": "package"})
                    or not _package_text_id(fn, name, sym.get("abi"))):
                raise ValueError(f"inconsistent Go declaration binding for {ident}, extract the CPG again")
            declared[ident].append(host)

    def check_use(ident, file, arch=None):
        fn = entries.get(ident)
        if fn is None:
            return
        owners = declared[ident]
        if (len(owners) != 1 or len(owners[0]["assembly"]) != 1
                or arch and arch != fn["goarch"]
                or file and PurePosixPath(file).parent != PurePosixPath(fn["file"]).parent):
            raise ValueError(f"inconsistent Go reference to {ident}, extract the CPG again")

    for host in hosts:
        for field in ("calls", "function_value_uses"):
            for item in host.get(field, ()):
                check_use(item["target"], host["file"], host.get("goarch"))
        for call in host.get("function_value_dispatches", ()):
            for target in dispatch_targets(call):
                check_use(target, host["file"], host.get("goarch"))
    for use in package_uses or ():
        check_use(use["target"], use.get("file"))


def _replay_scope(graph):
    """旧版单函数导出仍有全图的 TEXT 节点和编码边。只剔除确属同一图外 TEXT 的证据。"""
    bodies = {fn["id"] for fn in graph["functions"]}
    texts, nodes = set(), []
    for node in graph.get("nodes", ()):
        if node.get("kind") == "asm_text":
            texts.add(node.get("id"))
        elif node.get("kind") == "encoding":
            nodes.append(node)
    edges = [e for e in graph["edges"] if e.get("kind") == "encoded_by"]
    omitted = texts - bodies
    if omitted:
        outside = {}
        for node in nodes:
            ident = node.get("id")
            if isinstance(ident, str) and ident.endswith("/encoding"):
                owner = ident.rsplit("/", 3)[0]
                if owner in omitted:
                    outside[ident] = owner
        nodes = [n for n in nodes if n.get("id") not in outside]
        edges = [e for e in edges if not isinstance(e.get("from"), str)
                 or outside.get(e.get("to")) != e["from"].rsplit("/", 2)[0]]
    return texts != bodies, nodes, edges


_GO_ADDRESS_ALIAS = re.compile(r"\(\s*(" + "|".join(GO_REGISTER_ALIASES) + r")\s*([*)])")
_GO_TARGETS = {prefix + name: reg for name, reg in GO_REGISTER_ALIASES.items() for prefix in ("", "*", "* ")}


def _alias_evidence(arg):
    """拒绝别名原文与寄存器字段矛盾的旧图。地址中保留的旧名在重建副本中展开。"""
    raw = arg.get("raw")
    if arg.get("kind") == "register":
        return not isinstance(raw, str) or raw not in _GO_TARGETS or arg.get("register") == _GO_TARGETS[raw]
    if arg.get("kind") not in ("memory", "immediate"):
        return True
    base, index = arg.get("base"), arg.get("index")
    if isinstance(raw, str) and "(" in raw:
        for name, end in _GO_ADDRESS_ALIAS.findall(raw):
            if end == "*":
                if index not in (name, GO_REGISTER_ALIASES[name]):
                    return False
                index = None
            else:
                if base not in (name, GO_REGISTER_ALIASES[name]):
                    return False
                base = None
    return base not in GO_REGISTER_ALIASES and index not in GO_REGISTER_ALIASES


def _alias_targets_match(fn):
    """只允许控制转移的别名证据指向未解析的寄存器目标，不能改作同名标签。"""
    targets = {}
    for edge in fn.get("edges") or ():
        raw = edge.get("target")
        if raw in _GO_TARGETS:
            if (edge.get("target_kind") != "indirect" or edge.get("to") or edge.get("target_line")
                    or edge.get("unresolved_reason") != "indirect-target" or edge["from"] in targets):
                return False
            targets[edge["from"]] = edge
    for block in fn["blocks"]:
        code = block.get("instructions")
        if not code:
            continue
        ins = code[-1]
        args = ins.get("operands")
        if not args or ins.get("op") not in (ABI0_CALL, "JMP"):
            continue
        raw = args[-1].get("raw")
        if raw in _GO_TARGETS:
            edge = targets.pop(block["id"], {})
            if (len(args) != 1 or args[0].get("kind") != "register" or ins.get("args") != [raw]
                    or edge.get("target") != raw or edge.get("opcode") != ins["op"]
                    or edge.get("line") != ins.get("line")
                    or edge.get("kind") != ("call" if ins["op"] == ABI0_CALL else "jump")):
                return False
    return not targets


def graph_for_analysis(graph, *, consume=False, syntax_nodes=True):
    """从带类型的 AST 重建依赖。原图即使有角色字段，仍可能缺失到达定义边。"""
    if (graph.get("schema_version") != 1 or not graph.get("edges")
            or not all(isinstance(graph.get(k), list) for k in ("functions", "go_hosts", "edges"))
            or "status" not in graph or "go_source_sha256" not in graph):
        return None
    nodes, edges, encoded = [], [], set()
    for fn in graph["functions"]:
        if fn["goarch"] != "amd64":
            continue
        active = fn.get("build_active") is not False
        context_checked = False
        if active and (not fn.get("entry") or not fn.get("blocks") or "edges" not in fn
                       or not fn.get("reachable_blocks") or not fn.get("regions")):
            return None
        if not _alias_targets_match(fn):
            return None
        for block in fn["blocks"]:
            if active and not block.get("instructions"):
                return None
            for ins in block["instructions"]:
                if not ins.get("id") or not isinstance(ins.get("operands"), list):
                    return None
                if not all(map(_alias_evidence, ins["operands"])):
                    return None
                if "encoding_evidence" in ins:
                    if not context_checked:
                        if not encoding_context(fn):
                            return None
                        context_checked = True
                    if not verified_instruction(ins):
                        return None
                    encoded.add(fn["id"])
                    _emit_encoding(fn, ins, nodes, edges)
    # 完整图只信当前引用。裁剪图可能已丢失取址方，已有风险仍要保留。
    if type(graph.get("partial_assembly_scope", False)) is not bool:
        return None
    partial, saved_nodes, saved_edges = _replay_scope(graph)
    partial = partial or graph.get("partial_assembly_scope", False)
    excluded = {fn["id"] for fn in graph["functions"] if fn.get("possible_interior_entry")} if partial else set()
    if encoded or excluded:
        excluded.update(_raw_exclusions(graph["functions"], graph.get("data_symbol_references") or ()))
    else:
        excluded = None
    # 原始证据丢失时绝不能把 VEX 当成直接助记符的 EVEX 再分析。
    if (nodes != saved_nodes or edges != saved_edges
            or len({n["id"] for n in nodes}) != len(nodes)
            or encoded and encoded & excluded):
        return None

    # CLI 独占刚读入的图，可先释放旧节点和边。库调用只复制建图会改写的函数。
    if consume:
        cfg = graph
        cfg.pop("nodes", None)
        cfg.pop("edges")
    else:
        cfg = {k: v for k, v in graph.items() if k not in ("edges", "nodes")}
        cfg["functions"] = deepcopy([
            {k: v for k, v in fn.items() if k != "regions"} for fn in graph["functions"]
        ])
    if partial:
        # 重建节点后已看不到省略的 TEXT，后续重放仍要保留其已知取址风险。
        cfg["partial_assembly_scope"] = True
    for fn in cfg["functions"]:
        for block in fn["blocks"]:
            for ins in block["instructions"]:
                if fn["goarch"] == "amd64":
                    for arg in ins["operands"]:
                        for field in ("base", "index"):
                            if arg.get(field) in GO_REGISTER_ALIASES:
                                arg[field] = GO_REGISTER_ALIASES[arg[field]]
                for key in ("gc_pointer_writes", "callee", "callee_summary", "call_resolution"):
                    ins.pop(key, None)
    cfg["go_host_facts"] = {
        "functions": graph["go_hosts"], "source_sha256": graph["go_source_sha256"],
        "diagnostics": graph.get("host_diagnostics", []),
        "inactive_assembly": [fn["id"] for fn in graph["functions"] if fn.get("build_active") is False],
        "package_function_value_uses": graph.get("package_function_value_uses", []),
        "package_var_init_calls": graph.get("package_var_init_calls", []),
        "package_name_references": graph.get("package_name_references", []),
    }
    return build_cpg(cfg, syntax_nodes=syntax_nodes, _excluded=excluded)


def dispatch_targets(call):
    """缺失或 null 表示无已知目标。禁止将字符串拆成字符或把坏记录当成无目标。"""
    values = call.get("targets")
    if values is None:
        return ()
    if not isinstance(values, list) or not all(isinstance(fid, str) and fid for fid in values):
        raise ValueError("function_value_dispatches.targets must be a list of nonempty function IDs")
    return dict.fromkeys(values)


def build_cpg(cfg, *, syntax_nodes=True, _excluded=None):
    """由 CFG 和宿主信息组装 CPG。syntax_nodes=False 供内部分析与迁移计划重放使用。

    轻量图省略语法节点及指令后继边。导出完整图或使用 ValueFlow.successors 前必须按默认参数重建。
    """
    hosts = cfg.pop("go_host_facts")
    check_host_bindings(cfg["functions"], hosts["functions"], hosts.get("package_function_value_uses"))
    graph = {
        **cfg,
        "schema_version": 1,
        "nodes": [],
        "edges": [],
        "go_hosts": hosts["functions"],
        "go_source_sha256": hosts["source_sha256"],
        "host_diagnostics": hosts["diagnostics"],
        "package_function_value_uses": hosts.get("package_function_value_uses") or [],
        "package_var_init_calls": hosts.get("package_var_init_calls") or [],
        "package_name_references": hosts.get("package_name_references") or [],
    }
    inactive = set(hosts.get("inactive_assembly", []))
    functions, data_refs = graph["functions"], graph.get("data_symbol_references") or ()
    excluded = _decode_raw_functions(functions, data_refs, _excluded)
    entry_sensitive = {}
    # 次序不变：先完成全部函数准备与调用解析，再按原顺序逐个执行数据流；
    # 队列消费让已结束函数的 order/succ/pred/incoming/by_source 立即释放。
    prepared = deque(_prepare_function(f, graph, f["id"] in inactive, syntax_nodes, entry_sensitive) for f in functions)
    # 其他 TEXT 或 DATA 可直接指向块内地址，绕过除法、位扫描或变址所需的初始化。与原始编码复用一次引用扫描。
    if entry_sensitive:
        if excluded is None:
            excluded = _raw_exclusions(functions, data_refs)
        for fid in entry_sensitive.keys() & excluded:
            entry_sensitive[fid]["possible_interior_entry"] = True
        for fid in entry_sensitive.keys() - excluded:
            refine_tls_load(entry_sensitive[fid], graph.get("goos"))
    linked = connect_calls(graph, excluded)
    returns = {callee["id"]: {} for _, callee in linked if callee["goarch"] == "amd64"}
    while prepared:
        finish = prepared.popleft()
        if finish:
            finish(returns)
        del finish
    _call_summaries(linked, returns, graph["edges"], graph["functions"])
    for host in graph["go_hosts"]:
        graph["nodes"].append(
            {"kind": "go_function", "id": host["id"], "file": host["file"], "line": host["line"]}
        )
        for target in host.get("assembly", []):
            graph["edges"].append({"kind": "go_declaration", "from": host["id"], "to": target})
        for call in host.get("calls", []):
            cid = f"{host['id']}/call/{call['line']}/{call['column']}"
            graph["nodes"].append({"kind": "go_call", "id": cid, **call})
            graph["edges"].extend((
                {"kind": "contains", "from": host["id"], "to": cid},
                {"kind": "direct_call", "from": cid, "to": call["target"]},
            ))
            for index, guard in enumerate(call.get("lexical_guards", [])):
                gid = f"{cid}/condition/{guard['line']}/{index}"
                graph["nodes"].append({"kind": "go_condition", "id": gid, **guard})
                graph["edges"].append({"kind": "control_dependency", "from": gid, "to": cid})
        # 经包级函数变量的调用可能到达多个汇编入口，按 may_dispatch 边保留全部候选。
        for call in host.get("function_value_dispatches", []):
            did = f"{host['id']}/dispatch/{call['line']}/{call['column']}"
            graph["nodes"].append({"kind": "go_dispatch", "id": did, **call})
            graph["edges"].append({"kind": "contains", "from": host["id"], "to": did})
            for target in dispatch_targets(call):
                graph["edges"].append({"kind": "may_dispatch", "from": did, "to": target})
        for use in host.get("function_value_uses", []):
            uid = f"{host['id']}/value/{use['line']}/{use['column']}"
            graph["nodes"].append({"kind": "go_value_use", "id": uid, **use})
            graph["edges"].extend((
                {"kind": "contains", "from": host["id"], "to": uid},
                {"kind": "value_use", "from": uid, "to": use["target"]},
            ))
    for index, use in enumerate(hosts.get("package_function_value_uses") or []):
        uid = f"package:{use['target']}/value/{index}"
        graph["nodes"].append({"kind": "go_value_use", "id": uid, **use})
        graph["edges"].append({"kind": "value_use", "from": uid, "to": use["target"]})
    annotate_gc_pointer_writes(graph)
    graph["cpg_status"] = (
        "partial"
        if (
            cfg["status"] == "partial"
            or hosts["diagnostics"]
            or any(
                i["gaps"]
                for f in graph["functions"]
                for b in f["blocks"]
                if b["reachable"]
                for i in b["instructions"]
            )
        )
        else "complete"
    )
    return graph
