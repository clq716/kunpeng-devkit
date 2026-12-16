"""把已有 CPG 的到达定义投影为函数内唯一的值 ID，保留控制、访存、位宽和缺口。"""

from collections import defaultdict, deque

from plan9_isa import GPRS, unit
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
    for key in ("extension", "lane_effect", "undefined_flags", "encoding_evidence"):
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
        if pos == 0 and role == "read":
            if operand["kind"] == "immediate" and "value" in operand:
                op["constant"] = operand["value"]
                op["src"] = "const:" + str(operand["value"])
            elif operand["kind"] == "memory":
                op["src"] = op.get("loaded")
            else:
                op["src"] = _input(op, operand)
    # 内存读改写产生新值，不能把它的源操作数当成最终写回值。
    if op.get("memory") == "write" and op["kind"] == "copy":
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
    dependents = defaultdict(set)
    for edge in edges:
        src, dest = edge["from"], edge["to"]
        if edge["kind"] == "reaching_def" and src != "entry":
            dependents[src].add(dest)
    missing = {op["id"] for op in operations if op["gaps"]}
    queue = deque(sorted(missing))
    while queue:
        for use in dependents[queue.popleft()]:
            op = by_id.get(use)
            if op is None or op["gaps"]:
                continue
            op["gaps"].append("depends-on-unknown-value")
            queue.append(use)
    _constants(operations)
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
