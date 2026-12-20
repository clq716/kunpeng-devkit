"""按资产核对无栈叶函数。角色可换名，控制边、数据宽度、地址及操作次序必须逐项相符。"""

import json

from plan9_calls import frame_bytes, leaf_registers, matches_arg_size, plain_entry
from plan9_gc_safety import offset, simple_address
from plan9_isa import (GPRS, RETURN_BYTES, VECTOR_LAYOUTS, VECTOR_WIDTHS, integer_immediate, lanes, lookup, mask, operation_of, unit,
                       track_mxcsr, zeroes_register, zeroes_vector)
from plan9_operands import apply_operand_effects
from plan9_provenance import uses_high_byte
from plan9_vector import MASK_MOVES, UNSIGNED_COMPARE, condition_mask, vector_operation


_VECTOR_BITS = {"xmm": 128, "ymm": 256, "zmm": 512}
_VECTOR_KINDS = _VECTOR_BITS.keys() | {"mask"}
_DYNAMIC = VECTOR_LAYOUTS.keys() | MASK_MOVES | UNSIGNED_COMPARE


def _valid_operand(a, params):
    if type(a) is int or isinstance(a, str) and a.isidentifier():
        return True
    if not isinstance(a, dict):
        return False
    if set(a) == {"positive_zero"}:
        return a["positive_zero"] is True
    if set(a) == {"stack_param"}:
        start = a["stack_param"]
        return type(start) is int and any(start == off and size == RETURN_BYTES for _, off, size in params)
    if set(a) == {"fp"}:
        return type(a["fp"]) is int and a["fp"] >= 0
    if len(a) == 1 and (a.keys() & _VECTOR_KINDS or "package_flag" in a):
        role = next(iter(a.values()))
        return isinstance(role, str) and role.isidentifier()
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
        cursor = 0
        for group in layout:
            # ABI0 的返回区单独从下一个机器字边界开始。无返回值时参数区不补尾部。
            if group:
                cursor += -cursor % RETURN_BYTES
            for name, start, size in group:
                if (not isinstance(name, str) or type(start) is not int or start != cursor
                        or type(size) is not int or size <= 0):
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
                        or any(not isinstance(row, list) or not row or not isinstance(row[0], str)
                               or (operation_of(row[0]) == "opaque" and row[0] not in _DYNAMIC)
                               or not all(_valid_operand(a, layout[0] if idx == 1 else ())
                                          for idx, a in enumerate(row[1:], 1)) for row in steps[:-1])):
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


def _bind(registers, role, name, *, vector_bits=None):
    if vector_bits:
        if VECTOR_WIDTHS.get(name) != vector_bits:
            return False
        # 先核对指令使用的宽度，再让同一物理单元的不同视图共用角色。
        name = unit(name)
    elif name not in GPRS or name == "SP":
        return False
    return _bind_unit(registers, role, name)


def _bind_unit(registers, role, name):
    if role not in registers and name in registers.values():
        return False
    return registers.setdefault(role, name) == name


def _operand(expected, arg, registers, bits):
    if type(expected) is int:
        return integer_immediate(arg) == expected
    if isinstance(expected, str) or expected.keys() & _VECTOR_KINDS:
        if arg.get("kind") != "register" or arg.keys() - {"kind", "register", "register_class", "raw"}:
            return False
        name = arg.get("register")
        if isinstance(expected, dict):
            kind, role = next(iter(expected.items()))
            if kind == "mask":
                return mask(arg) and _bind_unit(registers, role, name)
            return _bind(registers, role, name, vector_bits=_VECTOR_BITS[kind])
        return _bind(registers, expected, unit(name) if bits == 8 else name)
    if "positive_zero" in expected:
        # lookup 已排除需加载常量池的浮点数，包括负零。
        return arg.get("kind") == "immediate" and "float" in arg
    if "stack_param" in expected:
        return (bits == RETURN_BYTES * 8 and simple_address(arg) and not arg.get("symbol")
                and not arg.get("scale") and arg.get("base") == "SP"
                and offset(arg) == expected["stack_param"] + RETURN_BYTES)
    if "index" in expected:
        if (arg.get("kind") != "memory" or arg.get("shift")
                or type(arg.get("scale")) is not int or arg["scale"] != expected["scale"]
                or not _bind(registers, expected["index"], arg.get("index"))):
            return False
    elif not simple_address(arg) or arg.get("scale"):
        return False
    if "package_flag" in expected:
        sym = arg.get("symbol") or {}
        name = sym.get("name")
        return (bits == 8 and not arg.get("base") and isinstance(name, str) and bool(name)
                and sym.get("pseudo") == "SB" and sym.get("linkage") == "package"
                and not sym.keys() - {"pseudo", "name", "linkage", "offset"}
                and offset(arg) == sym.get("offset", 0) == 0
                and _bind_unit(registers, expected["package_flag"], ("package", name)))
    if "fp" in expected:
        sym = arg.get("symbol") or {}
        return (not arg.get("base") and sym.get("pseudo") == "FP"
                and offset(arg) == sym.get("offset", offset(arg)) == expected["fp"])
    return (not arg.get("symbol") and offset(arg) == expected.get("offset", 0)
            and _bind(registers, expected["at"], arg.get("base")))


def _consistent_effects(ins, reads=(), writes=()):
    read, write, memory, gaps = set(reads), set(writes), [], []
    apply_operand_effects(ins["operands"], ins["roles"], "amd64", ins["op"], ins["width_bits"],
                          ins["write_width_bits"], ins.get("lane_effect"), read, write, memory, gaps)
    # 提取器在建图时才补入浮点控制与异常状态。保持与建图相同的顺序。
    derived = {"operation": ins["operation"], "reads": sorted(read), "writes": sorted(write)}
    track_mxcsr((derived,))
    return (not gaps and derived["reads"] == ins["reads"] and derived["writes"] == ins["writes"]
            and memory == ins["memory"])


def _checked_roles(opcode, ins, actual, encoded, fixed):
    """复算静态表和动态向量布局。返回操作数角色，任一证据矛盾都拒绝。"""
    if opcode in _DYNAMIC and not encoded:
        effect = condition_mask(opcode, actual) if opcode in MASK_MOVES else vector_operation(opcode, actual)
        if not effect:
            return None
        roles, width, lane = effect
        if (lane != ins.get("lane_effect") or lane.get("output") is None
                or lane["operation"] != ins["operation"] or roles != ins["roles"]
                or width != ins["width_bits"] or lane["lane_bits"] * lane["lanes"] != ins["write_width_bits"]
                or "constant_result" in ins):
            return None
        return tuple(roles) if _consistent_effects(ins) else None
    rule = lookup(opcode, actual, encoded)
    if (not rule or rule.constant_symbol or rule.operation != ins["operation"] or rule.width_bits != ins["width_bits"]
            or rule.write_width_bits != ins["write_width_bits"]):
        return None
    if zeroes_register(opcode, actual):
        if ins["roles"] != ["ignore", "write"] or ins.get("constant_result") != 0:
            return None
    else:
        lane = lanes(rule, actual)
        if list(rule.roles) != ins["roles"] or lane != ins.get("lane_effect"):
            return None
        if rule.write_width_bits and zeroes_vector(rule.operation, actual, lane):
            if ins.get("constant_result") != 0:
                return None
        elif "constant_result" in ins:
            return None
    # LOOP 等指令隐式读写的寄存器不可随普通角色一同重命名。
    if not GPRS.intersection(rule.reads + rule.writes).issubset(fixed.values()):
        return None
    return rule.roles if _consistent_effects(ins, rule.reads, rule.writes) else None


def _step(row, ins, registers, fixed, function):
    opcode, *args = row
    actual = ins["operands"]
    if (ins["op"] != opcode or ins["gaps"] or ins.get("repeat")
            or ins.get("traps") or ins.get("call_effect") or ins.get("undefined_flag_inputs") or uses_high_byte(ins)):
        return False
    # 只允许资产显式引用完整参数槽的编码读。机器 SP 不得在其他地址中替代 FP。
    stack = args and isinstance(args[0], dict) and "stack_param" in args[0]
    encoded = ins.get("encoding_evidence")
    if stack:
        if (not encoded or "SP" not in ins["reads"] or ins["roles"][:1] != ["read"]
                or set(function.get("reachable_blocks", ())) != {b["id"] for b in function["blocks"]}
                or leaf_registers(function) is None):
            return False
    elif "encoding_evidence" in ins:
        return False
    roles = _checked_roles(opcode, ins, actual, encoded, fixed)
    if roles is None:
        return False
    if roles == ("target",):
        return not args and not ins["memory"] and actual[0].get("kind") == "symbol"
    width = ins["width_bits"]
    if len(args) != len(actual) or not all(_operand(a, b, registers, width) for a, b in zip(args, actual)):
        return False
    # 整函数资产仅支持定宽访存，不把带掩码的分通道访问当成完整向量访问。
    return all(m["width_bits"] == width and "mask" not in m for m in ins["memory"])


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
        if len(code) != len(rows) or not all(_step(row, ins, registers, fixed, flow.function) for row, ins in zip(rows, code)):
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
