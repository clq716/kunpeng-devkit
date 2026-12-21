"""按资产核对无栈叶函数。角色可换名，控制边、数据宽度、地址及操作次序必须逐项相符。"""

import json
import re

import plan9_lane_graph
from analyzer_common import align_up, go_abi_slot
from plan9_calls import (abi0_move_effect, direct_symbol, eligible_frame, frame_bytes, leaf_registers,
                         matches_arg_size, plain_entry)
from plan9_gc_safety import offset, simple_address
from plan9_isa import (GPRS, RETURN_BYTES, VECTOR_LAYOUTS, VECTOR_WIDTHS, integer_immediate, lanes, literal_immediate,
                       lookup, mask, operation_of, unit,
                       track_mxcsr, zeroes_register, zeroes_vector)
from plan9_operands import apply_operand_effects
from plan9_provenance import uses_high_byte
from plan9_vnni import verified_encoding
from plan9_vector import MASK_MOVES, UNSIGNED_COMPARE, condition_mask, vector_operation


_WORD_SLOT_BYTES = {"uint": 8, "uint64": 8, "[]uint64": 24}
_VECTOR_BITS = {"xmm": 128, "ymm": 256, "zmm": 512}
_VECTOR_KINDS = _VECTOR_BITS.keys() | {"mask"}
_DYNAMIC = VECTOR_LAYOUTS.keys() | MASK_MOVES | UNSIGNED_COMPARE


_BYTE_SEQUENCE = re.compile(r"(?:[0-9a-f]{2}){1,64}")


def _valid_operand(a, params):
    if type(a) is int or isinstance(a, str) and a.isidentifier():
        return True
    if not isinstance(a, dict):
        return False
    if set(a) == {"static_bytes"}:
        value = a["static_bytes"]
        return isinstance(value, str) and _BYTE_SEQUENCE.fullmatch(value) is not None
    if set(a) == {"positive_zero"}:
        return a["positive_zero"] is True
    if set(a) == {"constant_symbol"}:
        name = a["constant_symbol"]
        return isinstance(name, str) and re.fullmatch(r"\$f(32\.[0-9a-f]{8}|64\.[0-9a-f]{16})", name) is not None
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


def _valid_step(row, params):
    if not isinstance(row, list) or not row or not isinstance(row[0], str):
        return False
    if row[0] == "abi0_memmove":
        return len(row) == 4 and all(isinstance(x, str) and x.isidentifier() for x in row[1:])
    if row[0] == "lane_graph":
        return len(row) == 2 and plan9_lane_graph.valid_layout(row[1])
    return ((operation_of(row[0]) != "opaque" or row[0] in _DYNAMIC)
            and all(_valid_operand(a, params if i == 1 else ()) for i, a in enumerate(row[1:], 1)))


def _variants(spec):
    """同布局的内核可以共用块。只替换显式的指令名或完整一行，展开后照常逐条校验。"""
    kernels = spec["kernels"]
    if "shared_blocks" not in spec:
        return kernels
    blocks = spec["shared_blocks"]
    if not isinstance(blocks, dict) or not blocks:
        raise ValueError("invalid shared blocks")
    expanded = {}
    for key, bindings in kernels.items():
        if not isinstance(bindings, dict) or not bindings:
            raise ValueError("missing instruction bindings")
        used = set()
        concrete = {}
        for role, steps in blocks.items():
            rows = []
            for step in steps[:-1]:
                op = step[0]
                if not op.startswith("$"):
                    rows.append(step)
                    continue
                used.add(op)
                choice = bindings[op]
                if isinstance(choice, str):
                    rows.append([choice, *step[1:]])
                elif len(step) == 1 and isinstance(choice, list):
                    rows.append(choice)
                else:
                    raise ValueError("invalid instruction binding")
            concrete[role] = [*rows, steps[-1]]
        if used != bindings.keys():
            raise ValueError("unused instruction binding")
        if concrete in expanded.values():
            raise ValueError("multiple kernels have identical instructions")
        expanded[key] = concrete
    return expanded


def _load(path):
    """按 ABI 布局和块数索引。坏资产不能静默退化成空结果。"""
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
        layout = [spec["params"], spec["results"]]
        cursor = 0
        for group in layout:
            # ABI0 的返回区单独从下一个机器字边界开始。无返回值时参数区不补尾部。
            if group:
                cursor = align_up(cursor, RETURN_BYTES)
            for name, start, size in group:
                slot = go_abi_slot(name) if isinstance(name, str) else None
                if (not slot or type(start) is not int or start != align_up(cursor, slot[1])
                        or type(size) is not int or size != slot[0]):
                    raise ValueError("invalid ABI slot")
                cursor = start + size
        fixed = spec.get("fixed_registers", {})
        if (not isinstance(fixed, dict) or any(not k.isidentifier() or v not in GPRS or v == "SP"
                                               for k, v in fixed.items())
                or len(set(fixed.values())) != len(fixed)):
            raise ValueError("invalid fixed registers")
        if (spec["schema_version"] != 1 or not cursor or not spec["kernels"]
                or not all(isinstance(slots, list) for slots in layout)):
            raise ValueError("missing kernels, invalid frame or schema")
        kernels = _variants(spec)
        for key, blocks in kernels.items():
            if not key or "entry" not in blocks:
                raise ValueError("missing name or entry")
            moves = [(steps, i) for steps in blocks.values() for i, row in enumerate(steps[:-1])
                     if isinstance(row, list) and row and row[0] == "abi0_memmove"]
            if moves:
                (steps, i), = moves
                if (i != len(steps) - 2 or set(steps[-1]) != {"next"}
                        or blocks[steps[-1]["next"]] != [["RET"], {"return": ""}]):
                    raise ValueError("ABI0 copy must immediately precede a return block")
            for steps in blocks.values():
                edges = steps[-1]
                if (len(steps) < 2 or set(edges) not in ({"next"}, {"jump"}, {"taken", "fallthrough"}, {"return"})
                        or any((target != "" if kind == "return" else target not in blocks) for kind, target in edges.items())
                        or any(not _valid_step(row, layout[0]) for row in steps[:-1])
                        or sum(row[0] == "lane_graph" for row in steps[:-1]) > 1):
                    raise ValueError(f"invalid instructions or edges in {key}")
        words = spec.get("word_view", False)
        if type(words) is not bool or words and (
                not layout[0] or len(layout[1]) not in (1, 2)
                or any(_WORD_SLOT_BYTES.get(t) != size for t, _, size in layout[0])
                or any(t != "uint64" or size != 8 for t, _, size in layout[1])):
            raise ValueError("invalid unsigned word view")
        return layout, cursor, fixed, kernels, words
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
        layout, size, fixed, kernels, words = _load(root / path)
        for key, blocks in kernels.items():
            if key in names:
                raise ValueError(f"Repeated whole shape: {key}")
            names.add(key)
            index.setdefault(len(blocks), []).append((layout, size, fixed, key, blocks, words))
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


def _operand(expected, arg, registers, bits, lane):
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
    if "positive_zero" in expected or "constant_symbol" in expected:
        if arg.get("kind") != "immediate" or "float" not in arg or not lane:
            return False
        if "positive_zero" in expected:
            return lane.get("zero_xmm") is True
        return lane.get("constant_symbol") == expected["constant_symbol"]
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


def _same_float(ins, operand):
    """只核对已提取的数值 token、括号和符号奇偶，不在此求值。"""
    raw = operand.get("raw")
    if not isinstance(raw, str) or not ins.get("args") or ins["args"][0] != raw or not raw.startswith("$"):
        return False
    text = raw[1:].replace(" ", "")
    rest = text.lstrip("+-(")
    prefix = text[:len(text) - len(rest)]
    literal = operand["float"]
    return (bool(prefix.count("-") % 2) == literal.startswith("-")
            and rest == literal.removeprefix("-") + ")" * prefix.count("("))


def _checked_roles(opcode, ins, actual, encoded, fixed):
    """复算静态表和动态向量布局。返回操作数角色，任一证据矛盾都拒绝。"""
    # 广播的源可以是内存、向量低位或整字。和提取器一样，优先核对实际操作数的动态布局。
    effect = None
    if not encoded:
        if opcode in MASK_MOVES:
            effect = condition_mask(opcode, actual)
        elif opcode in _DYNAMIC or operation_of(opcode) == "broadcast":
            effect = vector_operation(opcode, actual)
        if opcode in _DYNAMIC and not effect:
            return None
    if effect:
        roles, width, lane = effect
        if (lane != ins.get("lane_effect") or lane.get("output") is None
                or lane["operation"] != ins["operation"] or roles != ins["roles"]
                or width != ins["width_bits"] or lane["lane_bits"] * lane["lanes"] != ins["write_width_bits"]
                or "constant_result" in ins):
            return None
        return tuple(roles) if _consistent_effects(ins) else None
    rule = lookup(opcode, actual, encoded)
    if (not rule or rule.operation != ins["operation"] or rule.width_bits != ins["width_bits"]
            or rule.write_width_bits != ins["write_width_bits"]):
        return None
    if zeroes_register(opcode, actual):
        if ins["roles"] != ["ignore", "write"] or ins.get("constant_result") != 0:
            return None
    else:
        lane = lanes(rule, actual)
        if actual and "float" in actual[0] and not _same_float(ins, actual[0]):
            return None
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


def _static_read(arg, bits, value, function, raw):
    """只比较本文件内有完整初始化证据的静态只读表。不推断表外或变址读取。"""
    sym = arg.get("symbol") or {}
    name = sym.get("name")
    start = sym.get("offset", 0)
    tables = function.get("static_bytes")
    if (arg.get("kind") != "memory" or arg.keys() - {"raw", "kind", "symbol", "offset"}
            or sym.keys() - {"name", "static", "linkage", "pseudo", "offset"}
            or sym.get("pseudo") != "SB" or sym.get("linkage") != "bare" or sym.get("static") is not True
            or type(start) is not int or start < 0 or arg.get("offset", 0) != start
            or not isinstance(name, str) or not name or not isinstance(tables, dict)
            or not isinstance(raw, str) or arg.get("raw") != raw or bits != len(value) * 4):
        return False
    # 仅收简单表名和已核对的非负十进制偏移。拒绝回放记录中被替换的表。
    token = raw.replace(" ", "")
    if token != f"{name}<>+{start}(SB)" and (start != 0 or token != f"{name}<>(SB)"):
        return False
    data = tables.get(name)
    return (isinstance(data, str) and _BYTE_SEQUENCE.fullmatch(data) is not None
            and data[2 * start:2 * start + len(value)] == value)


def _unsupported(ins):
    return (ins["gaps"] or ins.get("repeat") or ins.get("traps") or ins.get("call_effect")
            or ins.get("undefined_flag_inputs") or uses_high_byte(ins))


def _step(row, ins, registers, fixed, function):
    opcode, *args = row
    actual = ins["operands"]
    if ins["op"] != opcode or _unsupported(ins):
        return False
    # 只允许资产显式引用完整参数槽的编码读。机器 SP 不得在其他地址中替代 FP。
    stack = args and isinstance(args[0], dict) and "stack_param" in args[0]
    encoded = ins.get("encoding_evidence")
    if "encoding_evidence" in ins and not verified_encoding(function, ins):
        return False
    if stack:
        if (not encoded or "SP" not in ins["reads"] or ins["roles"][:1] != ["read"]
                or set(function.get("reachable_blocks", ())) != {b["id"] for b in function["blocks"]}
                or leaf_registers(function) is None):
            return False
    elif "encoding_evidence" in ins:
        # 字节链只能重解为一条有向量布局的纯寄存器操作。
        if (not ins.get("lane_effect")
                or ins["memory"] or not actual or any(a.get("kind") != "register" for a in actual)
                or ins.get("args") != [a.get("register") for a in actual]):
            return False
    roles = _checked_roles(opcode, ins, actual, encoded, fixed)
    if roles is None:
        return False
    # 向量整组清零有隐含写集合。整函数形态不能用未被清零的高位单元替换累加器。
    if ins["operation"] == "zero-all-vectors":
        cleared = set(ins["writes"])
        used = (a.get("register") for block in function["blocks"]
                for inst in block["instructions"] for a in inst["operands"])
        if any(unit(reg) not in cleared for reg in used if reg in VECTOR_WIDTHS):
            return False
    if roles == ("target",):
        return not args and not ins["memory"] and actual[0].get("kind") == "symbol"
    width = ins["width_bits"]
    if len(args) != len(actual) or len(args) != len(roles):
        return False
    for i, (a, b, role) in enumerate(zip(args, actual, roles)):
        if isinstance(a, dict) and "static_bytes" in a:
            if (role != "read" or len(ins.get("args", ())) != len(actual)
                    or not _static_read(b, width, a["static_bytes"], function, ins["args"][i])):
                return False
        elif not _operand(a, b, registers, width, ins.get("lane_effect")):
            return False
    # 整函数资产仅支持定宽访存，不把带掩码的分通道访问当成完整向量访问。
    return all(m["width_bits"] == width and "mask" not in m for m in ins["memory"])


def _match_rows(rows, code, registers, fixed, function):
    """每块至多一段自包含的通道计算。前后仍按逐条规则核实，不跨块借用向量值。"""
    if len(code) == len(rows):
        return all(_step(row, ins, registers, fixed, function) for row, ins in zip(rows, code))
    if len(code) < len(rows) or not any(row[0] == "lane_graph" for row in rows):
        return False

    def constant(ins, expected):
        return (len(ins.get("args") or ()) == 2
                and _static_read(ins["operands"][0], ins["width_bits"], expected, function, ins["args"][0]))

    def checked(ins):
        if _unsupported(ins) or "encoding_evidence" in ins:
            return None
        return _checked_roles(ins["op"], ins, ins["operands"], None, fixed)

    extra = len(code) - len(rows)
    cursor = 0
    for row in rows:
        if row[0] == "lane_graph":
            spec = row[1]
            base = registers.get(spec["at"])
            end = cursor + extra + 1
            if base not in GPRS or not plan9_lane_graph.matches(spec, code[cursor:end], base, constant, checked):
                return False
            cursor = end
        elif not _step(row, code[cursor], registers, fixed, function):
            return False
        else:
            cursor += 1
    return cursor == len(code)


def _branch_target(edge, branch, flow):
    """直接 PC 分支按本 TEXT 内的指令序号复核，标签边仍按名称核验。"""
    if edge.get("opcode") != branch["op"]:
        return False
    operand = branch["operands"][0]
    text = edge.get("target")
    if edge.get("target_kind") == "local-label":
        return operand.get("symbol") == {"name": text}
    if (edge.get("target_kind") != "pc-relative" or not isinstance(text, str)
            or branch.get("args") != [text] or edge.get("line") != branch["line"]
            or operand.get("raw") != text or operand.keys() != {"kind", "raw", "symbol"}):
        return False
    target = flow.blocks[edge["to"]]["instructions"]
    raw = text.replace(" ", "")
    if not target or edge.get("target_line") != target[0]["line"] or not raw.endswith("(PC)"):
        return False
    # 提取器已给出完整指令序。PC 指向分支本身，偏移不是字节数。
    distance = flow.position[target[0]["id"]] - flow.position[branch["id"]]
    symbol = operand.get("symbol")
    return (isinstance(symbol, dict) and not symbol.keys() - {"name", "pseudo", "offset"}
            and symbol.get("name") == symbol.get("pseudo") == "PC"
            and type(symbol.get("offset", 0)) is int
            and literal_immediate("$" + raw[:-4]) == symbol.get("offset", 0) == distance)


def _terminal_move(flow):
    """只核对末尾 ABI0 搬移的调用边，不改变图中其他调用或寄存器的保守效果。"""
    fn = flow.function
    if eligible_frame(fn) != 3 * RETURN_BYTES or fn.get("args_size") is None:
        return None
    calls = [ins for ins in flow.code.values() if ins["operation"] == "call"]
    if len(calls) != 1:
        return None
    call = calls[0]
    symbol = direct_symbol(call)
    if (call["op"] != "CALL" or call.get("flow") != "call" or call.get("roles") != ["target"]
            or call["gaps"] != ["call-effects-require-summary"] or call["memory"]
            or call.get("call_effect") != {"restores_frame_base": True}
            or call.get("repeat") or call.get("traps") or "encoding_evidence" in call
            or symbol != {"package": "runtime", "name": "memmove", "pseudo": "SB", "linkage": "package"}
            or (fn.get("caller_live_out") or {}) not in ({}, {"SP": [call["id"]]})):
        return None
    target = call["operands"][0]
    if (target.get("kind") != "memory" or target.keys() - {"kind", "symbol", "raw"}
            or not isinstance(target.get("raw"), str) or call["args"] != [target["raw"]]
            or "".join(call["args"][0].split()) != "runtime·memmove(SB)"):
        return None
    # 建图时已将未知调用的读写展开到整个函数的活跃寄存器集合。
    active = sorted({r for i in flow.code.values() if i is not call for r in i["reads"] + i["writes"]})
    if call["reads"] != active or call["writes"] != active:
        return None
    edges = [e for e in fn["edges"] if e["kind"] == "call"]
    if len(edges) != 1:
        return None
    edge = edges[0]
    block = flow.blocks.get(edge["from"])
    if (not block or block["instructions"][-1] != call or edge.get("to") or edge.get("unresolved_reason")
            or edge.get("target") != call["args"][0] or edge.get("target_kind") != "symbol"
            or edge.get("opcode") != "CALL"):
        return None
    return call


def _move_slots(row, code, registers, fixed):
    """按资产的目标、源、长度角色复核三个栈槽。禁止别名、短写与偏移变化。"""
    if len(code) != 3:
        return False
    for pos, (role, ins) in enumerate(zip(row[1:], code)):
        args = ins["operands"]
        if (ins["op"] != "MOVQ" or _unsupported(ins) or "encoding_evidence" in ins or len(args) != 2
                or _checked_roles("MOVQ", ins, args, None, fixed) != ("read", "write")
                or not _operand(role, args[0], registers, 64, None)
                or args[1].get("kind") != "memory" or args[1].get("base") != "SP"
                or args[1].keys() - {"kind", "base", "offset", "raw"}
                or offset(args[1]) != pos * RETURN_BYTES
                or ins.get("args") != [args[0]["register"], args[1].get("raw")]
                or not isinstance(args[1].get("raw"), str)
                or "".join(args[1]["raw"].split()) != f"{pos * RETURN_BYTES}(SP)"):
            return False
    return True


def _matches(flow, blocks, fixed, move=None):
    """由入口和出边角色给出唯一对应，拒绝额外边、合并不同角色或未覆盖的块。"""
    order = list(flow.blocks)
    entry = flow.function["entry"]
    if entry != order[0] or len(order) != len(flow.function["blocks"]):
        return False
    following = dict(zip(order, order[1:]))
    outgoing = {block: [] for block in order}
    for edge in flow.function["edges"]:
        block, kind, target = edge["from"], edge["kind"], edge.get("to")
        if move and kind == "call":
            continue  # _terminal_move 已逐项核对唯一外调边。
        if (edge.get("unresolved_reason") or block not in outgoing
                or (kind != "return" and target not in outgoing)
                or (kind == "return" and target)
                or (kind in ("next", "fallthrough") and following.get(block) != target)
                or (kind in ("jump", "taken") and edge.get("target_kind") == "local-label"
                    and edge.get("target") not in flow.blocks[target].get("labels", []))):
            return False
        outgoing[block].append(edge)
    mapping, registers = {"entry": entry}, fixed.copy()
    work = ["entry"]
    while work:
        role = work.pop()
        block = mapping[role]
        code = flow.blocks[block]["instructions"]
        *rows, exits = blocks[role]
        if rows[-1][0] == "abi0_memmove":
            if (not move or len(code) != len(rows) + 3 or code[-1] != move
                    or not _move_slots(rows[-1], code[-4:-1], registers, fixed)):
                return False
            rows, code = rows[:-1], code[:-4]
        if not _match_rows(rows, code, registers, fixed, flow.function):
            return False
        edges = outgoing[block]
        if len(edges) != len(exits) or {e["kind"] for e in edges} != set(exits):
            return False
        for edge in edges:
            kind, target = edge["kind"], edge.get("to", "")
            if kind in ("taken", "jump") and not _branch_target(edge, code[-1], flow):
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


def word_view(frame):
    """同一具名整字及其切片可按 uint64 布局计算。原生 uint 参数须独立保留。"""
    if not frame or frame.get("complete") is not True:
        return None
    params, results = frame.get("params"), frame.get("results")
    if not params or not results or len(results) not in (1, 2):
        return None
    word = results[0].get("word")
    if not isinstance(word, dict):
        return None
    name, base = word.get("name"), word.get("underlying")
    if (not isinstance(name, str) or not name.isidentifier() or name == "_"
            or base not in ("uint", "uint64") or type(word.get("bytes")) is not int
            or type(word.get("align")) is not int or word["bytes"] != 8 or word["align"] != 8):
        return None
    typ = results[0].get("type")
    if (not isinstance(typ, str) or not typ.endswith("." + name)
            or not typ.removesuffix("." + name).isidentifier()
            or any(r.get("word") != word or r.get("type") != typ or r.get("size") != 8 for r in results)):
        return None
    types = {typ: "uint64", "[]" + typ: "[]uint64", "uint": "uint"}
    abi = []
    for p in params:
        t = types.get(p["type"]) if isinstance(p.get("type"), str) else None
        if (not t or p.get("size") != _WORD_SLOT_BYTES[t]
                or ("word" in p if t == "uint" else p.get("word") != word)):
            return None
        abi.append(t)
    return {"name": name, "underlying": base, "package": typ.removesuffix("." + name),
            "parameters": len(params), "abi_params": abi, "results": len(results)}


def whole_facts(flow, frame, profiles):
    eligible = profiles.get(len(flow.blocks))
    fn = flow.function
    if (not eligible or not frame or not frame.get("complete") or flow.blocks.keys() != flow.reachable
            or not all(b.get("reachable") for b in fn["blocks"]) or not plain_entry(fn, kernel=True)):
        return []
    move = None
    if frame_bytes(fn) != 0 or fn.get("caller_live_out"):
        move = _terminal_move(flow)
        if not move:
            return []
    actual = [[[s.get("type"), s.get("offset"), s.get("size")] for s in (frame.get(k) or [])]
              for k in ("params", "results")]
    result = []
    view = word_view(frame)
    normalized = None
    if view:
        abi = [view["abi_params"], ["uint64"] * view["results"]]
        normalized = [[[t, off, n] for t, (_, off, n) in zip(types, slots)] for types, slots in zip(abi, actual)]
    for layout, size, fixed, key, blocks, words in eligible:
        if actual != layout and (not words or normalized != layout):
            continue
        if matches_arg_size(fn, size) and _matches(flow, blocks, fixed, move):
            fact = {"operation": key, "whole_shape": key, "anchor": flow.order[0], "certainty": "observed",
                    "evidence": [flow.short(i) for i in flow.order]}
            if move:
                fact["terminal_call"] = abi0_move_effect(flow.short(move["id"]))
            if actual != layout:
                fact["word_view"] = view
            result.append(fact)
    return result
