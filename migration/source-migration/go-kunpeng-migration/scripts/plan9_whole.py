"""按资产核对无栈叶函数。角色可换名，控制边、数据宽度、地址及操作次序必须逐项相符。"""

import json

from plan9_calls import frame_bytes, matches_arg_size, plain_entry
from plan9_gc_safety import offset, simple_address
from plan9_isa import (GPRS, VECTOR_WIDTHS, integer_immediate, lanes, lookup, operation_of, unit,
                       zeroes_register, zeroes_vector)
from plan9_provenance import uses_high_byte


def _valid_operand(a):
    if type(a) is int or isinstance(a, str) and a.isidentifier():
        return True
    if not isinstance(a, dict):
        return False
    if set(a) == {"fp"}:
        return type(a["fp"]) is int and a["fp"] >= 0
    if set(a) == {"xmm"}:
        return isinstance(a["xmm"], str) and a["xmm"].isidentifier()
    if "index" in a or "scale" in a:
        if (not isinstance(a.get("index"), str) or not a["index"].isidentifier()
                or type(a.get("scale")) is not int or a["scale"] not in (1, 2, 4, 8)):
            return False
        a = {k: v for k, v in a.items() if k not in ("index", "scale")}
    return (set(a) <= {"at", "offset"} and isinstance(a.get("at"), str)
            and a["at"].isidentifier() and type(a.get("offset", 0)) is int)


def _load(path):
    """按 ABI 布局和块数索引。坏资产不能静默退化成空结果。"""
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
        layout = [spec["params"], spec["results"]]
        slots = [s for group in layout for s in group]
        cursor = 0
        for name, start, size in slots:
            if not isinstance(name, str) or type(start) is not int or start != cursor or type(size) is not int or size <= 0:
                raise ValueError("invalid ABI slot")
            cursor += size
        fixed = spec.get("fixed_registers", {})
        if (not isinstance(fixed, dict) or any(not k.isidentifier() or v not in GPRS or v == "SP"
                                               for k, v in fixed.items())
                or len(set(fixed.values())) != len(fixed)):
            raise ValueError("invalid fixed registers")
        if (spec["schema_version"] != 1 or not cursor or not spec["kernels"]
                or not all(isinstance(slots, list) for slots in layout)):
            raise ValueError("missing kernels, invalid frame or schema")
        for key, blocks in spec["kernels"].items():
            if not key or "entry" not in blocks:
                raise ValueError("missing name or entry")
            for steps in blocks.values():
                edges = steps[-1]
                if (len(steps) < 2 or set(edges) not in ({"next"}, {"jump"}, {"taken", "fallthrough"}, {"return"})
                        or any((target != "" if kind == "return" else target not in blocks) for kind, target in edges.items())
                        or any(not isinstance(row, list) or not row or operation_of(row[0]) == "opaque"
                               or not all(map(_valid_operand, row[1:])) for row in steps[:-1])):
                    raise ValueError(f"invalid instructions or edges in {key}")
        return layout, cursor, fixed, spec["kernels"]
    except (OSError, TypeError, AttributeError, KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"Invalid whole-function rules {path}: {exc}") from exc


def load_profiles(root, profiles):
    """以块数预筛。每个形态有唯一标识，由入口角色及出边定位每个块。"""
    index, names = {}, set()
    if not isinstance(profiles, list) or not profiles:
        raise ValueError(f"Missing whole_profiles in {root}")
    for path in profiles:
        if not isinstance(path, str) or not path.endswith(".json") or (root / path).name != path:
            raise ValueError(f"Invalid whole profile: {path!r}")
        layout, size, fixed, kernels = _load(root / path)
        for key, blocks in kernels.items():
            if key in names:
                raise ValueError(f"Repeated whole shape: {key}")
            names.add(key)
            index.setdefault(len(blocks), []).append((layout, size, fixed, key, blocks))
    return index


def _bind(registers, role, name, *, xmm=False):
    if xmm:
        if VECTOR_WIDTHS.get(name) != 128:
            return False
    elif name not in GPRS or name == "SP":
        return False
    if role not in registers and name in registers.values():
        return False
    return registers.setdefault(role, name) == name


def _operand(expected, arg, registers, bits):
    if type(expected) is int:
        return integer_immediate(arg) == expected
    if isinstance(expected, str) or "xmm" in expected:
        if arg.get("kind") != "register" or arg.keys() - {"kind", "register", "register_class", "raw"}:
            return False
        name = arg.get("register")
        if isinstance(expected, dict):
            return _bind(registers, expected["xmm"], name, xmm=True)
        return _bind(registers, expected, unit(name) if bits == 8 else name)
    if "index" in expected:
        if (arg.get("kind") != "memory" or arg.get("shift")
                or type(arg.get("scale")) is not int or arg["scale"] != expected["scale"]
                or not _bind(registers, expected["index"], arg.get("index"))):
            return False
    elif not simple_address(arg) or arg.get("scale"):
        return False
    if "fp" in expected:
        sym = arg.get("symbol") or {}
        return (not arg.get("base") and sym.get("pseudo") == "FP"
                and offset(arg) == sym.get("offset", offset(arg)) == expected["fp"])
    return (not arg.get("symbol") and offset(arg) == expected.get("offset", 0)
            and _bind(registers, expected["at"], arg.get("base")))


def _step(row, ins, registers, fixed):
    opcode, *args = row
    actual = ins["operands"]
    if (ins["op"] != opcode or ins["gaps"] or ins.get("encoding_evidence") or ins.get("repeat")
            or ins.get("traps") or ins.get("call_effect") or ins.get("undefined_flag_inputs") or uses_high_byte(ins)):
        return False
    rule = lookup(opcode, actual)
    if (not rule or rule.operation != ins["operation"] or rule.width_bits != ins["width_bits"]
            or rule.write_width_bits != ins["write_width_bits"]):
        return False
    if zeroes_register(opcode, actual):
        if ins["roles"] != ["ignore", "write"] or ins.get("constant_result") != 0:
            return False
    else:
        lane = lanes(rule, actual)
        if list(rule.roles) != ins["roles"] or lane != ins.get("lane_effect"):
            return False
        if rule.write_width_bits and zeroes_vector(rule.operation, actual, lane):
            if ins.get("constant_result") != 0:
                return False
        elif "constant_result" in ins:
            return False
    # LOOP 等指令隐式读写的寄存器不可随普通角色一同重命名。
    for implicit, actual_regs in ((rule.reads, ins["reads"]), (rule.writes, ins["writes"])):
        required = GPRS.intersection(implicit)
        if not required.issubset(fixed.values()) or not required.issubset(actual_regs):
            return False
    if rule.roles == ("target",):
        return (not args and not ins["memory"] and actual[0].get("kind") == "symbol"
                and set(ins["reads"]) == set(rule.reads) and set(ins["writes"]) == set(rule.writes))
    if len(args) != len(actual) or not all(_operand(a, b, registers, rule.width_bits) for a, b in zip(args, actual)):
        return False
    accesses = [i for i, a in enumerate(actual) if a["kind"] == "memory"]
    return len(accesses) == len(ins["memory"]) and all(
        m["operand"] == i and m["address"] == actual[i] and m["access"] == rule.roles[i]
        and m["width_bits"] == rule.width_bits for i, m in zip(accesses, ins["memory"]))


def _matches(flow, blocks, fixed):
    """由入口和出边角色给出唯一对应，拒绝额外边、合并不同角色或未覆盖的块。"""
    order = list(flow.blocks)
    entry = flow.function["entry"]
    if entry != order[0] or len(order) != len(flow.function["blocks"]):
        return False
    following = dict(zip(order, order[1:]))
    outgoing = {block: [] for block in order}
    for edge in flow.function["edges"]:
        block, kind, target = edge["from"], edge["kind"], edge.get("to")
        if (edge.get("unresolved_reason") or block not in outgoing
                or (kind != "return" and target not in outgoing)
                or (kind == "return" and target)
                or (kind in ("next", "fallthrough") and following.get(block) != target)
                or (kind in ("jump", "taken") and edge.get("target") not in flow.blocks[target].get("labels", []))):
            return False
        outgoing[block].append(edge)
    mapping, registers = {"entry": entry}, fixed.copy()
    work = ["entry"]
    while work:
        role = work.pop()
        block = mapping[role]
        code = flow.blocks[block]["instructions"]
        *rows, exits = blocks[role]
        if len(code) != len(rows) or not all(_step(row, ins, registers, fixed) for row, ins in zip(rows, code)):
            return False
        edges = outgoing[block]
        if len(edges) != len(exits) or {e["kind"] for e in edges} != set(exits):
            return False
        for edge in edges:
            kind, target = edge["kind"], edge.get("to", "")
            if kind in ("taken", "jump") and (edge.get("target_kind") != "local-label"
                    or edge.get("opcode") != code[-1]["op"]
                    or code[-1]["operands"][0].get("symbol") != {"name": edge.get("target")}):
                return False
            if kind == "return":
                continue
            child = exits[kind]
            if child in mapping:
                if mapping[child] != target:
                    return False
            else:
                if target not in flow.blocks or target in mapping.values():
                    return False
                mapping[child] = target
                work.append(child)
    return len(mapping) == len(blocks)


def whole_facts(flow, frame, profiles):
    eligible = profiles.get(len(flow.blocks))
    fn = flow.function
    if (not eligible or not frame or not frame.get("complete") or flow.blocks.keys() != flow.reachable
            or not all(b.get("reachable") for b in fn["blocks"]) or fn.get("caller_live_out")
            or not plain_entry(fn) or frame_bytes(fn) != 0):
        return []
    actual = [[[s.get("type"), s.get("offset"), s.get("size")] for s in (frame.get(k) or [])]
              for k in ("params", "results")]
    return [{"operation": key, "whole_shape": key, "anchor": flow.order[0], "certainty": "observed",
             "evidence": [flow.short(i) for i in flow.order]}
            for layout, size, fixed, key, blocks in eligible
            if actual == layout and matches_arg_size(fn, size) and _matches(flow, blocks, fixed)]
