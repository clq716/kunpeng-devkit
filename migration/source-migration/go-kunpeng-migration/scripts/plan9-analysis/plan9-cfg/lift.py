"""把已算出的事实投影成逐函数的行为视图，每条语句都能回查到原操作 ID。

只读取 `Report.write` 已得到的操作、数据流边、区域、写点、事实与缺口；不解析汇编文本，不重新匹配，
也不改写任何输入。值沿用现有 ID：`bNNN/iMM:单元`、`entry:单元`、`bNNN:in:单元`（块入口合流）、
`bNNN/iMM:memory`（加载值）。语义由操作类别、位宽和操作数确定的运算写成公式，其余按原助记符、
输入和输出原样列出，不补公式。
"""

from collections import defaultdict
import json
import re

from plan9_frame import stack_change
from plan9_provenance import absolute_address
from plan9_regions import store_params
from plan9_isa import CONDITIONS, COUNT_BRANCHES, FLAGS, MEMORY_ORDERING, SEGMENT_REGISTERS, VECTOR_WIDTHS, effective_address


LIST_LIMIT = 16
_ROLE_POSITION = {"src": 0, "src2": 1, "src3": 2}
# 中缀运算：结果 := 旧值 <符号> 右操作数。键是引擎的规范操作名。
_INFIX = {"add": "+", "sub": "-", "and": "&", "or": "|", "xor": "^", "mul": "*"}
_CARRY = {"adc": ("+", "CF"), "sbb": ("-", "CF"), "adcx": ("+", "CF"), "adox": ("+", "OF")}
_SHIFT = {"shl": "<<", "shr": ">>u", "sar": ">>s"}
_FUNCTION = {"bswap", "popcnt", "tzcnt", "lzcnt", "bsf", "bsr", "bextr", "bzhi"}
# 向量类别的中缀形式，键去掉 `packed-` 前缀。
_PACKED = {"add": "+", "sub": "-", "and": "&", "or": "|", "xor": "^", "and-not": "&", "not": "~", "abs": "abs",
           "min-unsigned": "min.u", "min-signed": "min.s", "max-unsigned": "max.u", "max-signed": "max.s",
           "shift-left": "<<", "shift-right": ">>u", "sar": ">>s", "average-unsigned": "avg.u"}
_ARITHMETIC = set(_INFIX) | set(_CARRY) | set(_SHIFT) | set(_FUNCTION) | {
    "andn", "rorx", "rol", "ror", "shld", "shrd", "crc32c", "carryless-mul", "not", "neg"} | {
    "packed-" + name for name in _PACKED if name not in ("not", "abs")}
# 没有数据结果、只写标志的比较类操作。
_COMPARE = {"compare", "test", "float-compare", "float-unordered-compare", "ktest", "kortest", "packed-test"}
# ZF 等于“结果为零”的运算。位扫描类指令的 ZF 表示源为零，不在此列，不能套用同一种含义。
_ZF_IS_RESULT = {"add", "sub", "and", "or", "xor", "not", "neg", "inc", "dec", "adc", "sbb",
                 "shl", "shr", "sar", "shld", "shrd", "andn"}
_UNIT = re.compile(r"b(\d+)(?:/i(\d+)|:in)?:(.+)")
_LANE_KEYS = {"inputs", "output", "operation", "reads_old_destination", "lanes", "lane_bits", "memory_operand"}


def _number(block):
    return int(block[1:])


def _unit(value):
    return value.rsplit(":", 1)[-1]


def _width(value):
    """值所在单元的全宽：向量按寄存器类别，其余按 64 位。"""
    return VECTOR_WIDTHS.get(_unit(value), 64)


def _key(value):
    """值的程序顺序：入口值最前，块入口的合流值排在该块指令之前。"""
    match = _UNIT.match(value)
    if not match:
        return 1 << 30, 0, str(value)
    return int(match[1]), int(match[2]) if match[2] else -1 if ":in:" in value else 0, match[3]


def _short(ident):
    return "/".join(ident.rsplit("/", 2)[-2:]) if ident else "?"


def _pack(names):
    """把同前缀的连续编号压成区间，例如 `Z0..Z3,Z5`。"""
    groups, out = defaultdict(list), []
    for name in sorted(set(names)):
        match = re.fullmatch(r"([A-Z]+)(\d+)", name)
        if match:
            groups[match[1]].append(int(match[2]))
        else:
            out.append(name)
    for prefix, numbers in sorted(groups.items()):
        runs, start, previous = [], None, None
        for number in sorted(numbers):
            if previous is not None and number == previous + 1:
                previous = number
                continue
            if start is not None:
                runs.append((start, previous))
            start = previous = number
        if start is not None:
            runs.append((start, previous))
        out.extend(f"{prefix}{a}" if a == b else f"{prefix}{a}..{prefix}{b}" for a, b in runs)
    return ",".join(out)


def _list(items, limit=LIST_LIMIT):
    """列表显示到上限为止，超出部分给出数量。完整集合仍在原始明细里。"""
    items = list(items)
    return ", ".join(items[:limit]) + (f", +{len(items) - limit} more" if len(items) > limit else "")


def _symbol(symbol):
    name = symbol.get("name", "")
    if symbol.get("linkage") == "package":
        name = symbol.get("package", "") + "·" + name
    if symbol.get("static"):
        name += "<>"
    if symbol.get("abi"):
        name += f"<{symbol['abi']}>"
    if symbol.get("offset"):
        name += f"{symbol['offset']:+d}"
    return name + f"({symbol['pseudo']})" if symbol.get("pseudo") else name


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class View:
    """投影结果。`text` 是 lifted.txt 全文；`lines` 逐行给出正文、所属区域、操作、事件与值；`stats` 是展示计数。"""

    def __init__(self, text, lines, stats):
        self.text = text
        self.lines = lines
        self.stats = stats

    def operations(self):
        """每个操作 ID 首次出现的行号。"""
        found = {}
        for line in self.lines:
            for oid in line["operations"]:
                found.setdefault(oid, line["n"])
        return found


class _Projector:
    def __init__(self, function, ops, edges, regions, gaps, facts):
        self.fn = function
        self.ops = ops
        self.by_id = {op["id"]: op for op in ops}
        self.in_block = defaultdict(list)
        for op in ops:
            self.in_block[op["block"]].append(op)
        self.last = {block: items[-1] for block, items in self.in_block.items()}
        self.gaps = gaps
        self.lines = []
        self.stats = {"dead_flags_omitted": 0, "flag_writes_shown": 0, "normalized_copies": 0,
                      "structural": 0, "unprojected": 0, "errors": 0}
        cfg = function.get("cfg") or []
        self.reach = set(function.get("reachable_blocks") or ()) | set(self.in_block)
        self.succ = defaultdict(list)
        for edge in cfg:
            if edge["from"] in self.reach:
                self.succ[edge["from"]].append(edge)
        self.pred, self.kinds = defaultdict(list), {}
        for outgoing in self.succ.values():
            for edge in outgoing:
                if edge.get("to"):
                    self.pred[edge["to"]].append(edge)
                self.kinds[edge["from"], edge.get("to")] = edge["kind"]
        # 未解析的控制边可能把控制带到未分析的代码；跳出函数的尾跳把控制交给未分析的代码，引擎不核对它读取的标志。
        # 任一存在时显示全部标志写入。
        self.unchecked = sorted({edge["from"] for edge in cfg if edge["from"] in self.reach and (
            edge.get("unresolved_reason") or edge["kind"] == "jump" and not edge.get("to"))}, key=_number)
        self.trusted = not self.unchecked
        self.readers = defaultdict(set)
        for op in ops:
            for choices in op["reads"].values():
                for value in choices:
                    self.readers[value].add(op["id"])
        # 只读表的引用站点按操作索引，加载行旁直接给出读到的字节，不必回看 .s。
        self.table_refs = defaultdict(list)
        for table in function.get("data_tables") or ():
            for ref in table.get("refs") or ():
                self.table_refs[ref["op"]].append((table, ref))
        self.alias = {op["result"]: op["src"] for op in ops if self._pure_copy(op)}
        self.resolved = {}
        self.stats["normalized_copies"] = len(self.alias)
        self.guards = defaultdict(list)
        for edge in edges:
            if edge["kind"] == "control_dependency":
                self.guards[edge["to"]].append(edge)
        loops = [region for region in regions if region.get("kind") == "loop" and region["header"] in self.reach]
        self.children = defaultdict(list)
        for loop in loops:
            parents = [other for other in loops if other is not loop and loop["header"] in other["blocks"]]
            self.children[min(parents, key=lambda other: len(other["blocks"]))["header"] if parents else None].append(loop)
        self.direct = {}
        for loop in loops:
            nested = {block for inner in self.children[loop["header"]] for block in inner["blocks"]}
            self.direct[loop["header"]] = sorted((set(loop["blocks"]) & self.reach) - nested, key=_number)
        self.top = sorted(self.reach - {block for loop in loops for block in loop["blocks"]}, key=_number)
        self.exits = {op["block"] for op in ops if op["kind"] == "return"}
        self.entry = function.get("entry") or (min(self.reach, key=_number) if self.reach else None)
        self.carried = set()
        # 循环携带值查询的反向索引：首次分析循环时构建一次，无循环的函数不构建、不占内存。
        self.dependencies = None
        self.calls = {call["id"]: call for call in function.get("macro_calls") or ()}
        self.templates = {item["id"]: item for item in function.get("macro_templates") or ()}
        self.merged = defaultdict(set)
        for op in ops:
            for merged, choices in op.get("merged", {}).items():
                self.merged[merged].update(choices)
        self.op_gaps, self.block_gaps, self.open = defaultdict(list), defaultdict(list), []
        for gap in gaps:
            if gap.get("operation") in self.by_id:
                self.op_gaps[gap["operation"]].append(gap["reason"])
            elif gap.get("block") in self.reach:
                self.block_gaps[gap["block"]].append(gap)
            else:
                self.open.append(gap)
        self.sites = defaultdict(list)
        for fact in facts:
            if fact.get("certainty") != "unknown":
                for oid in fact["operations"]:
                    if oid in self.by_id:
                        self.sites[oid].append(fact)
        sinks = function.get("sinks") or {}
        self.returns = {item["instruction"]: item for item in sinks.get("abi_returns") or ()}
        self.stores = {item["instruction"]: item for item in sinks.get("state_writes") or ()}
        self.data_reads = {item["instruction"]: item for item in function.get("data_reads") or ()}
        self.stack = {item["instruction"]: item for item in function.get("stack_writes") or ()}

    def _pure_copy(self, op):
        """整宽、单定义、不带扩展或掩码的寄存器复制，结果与来源是同一个值。"""
        result = op.get("result")
        return bool(
            op["kind"] in ("copy", "move") and result and "src" in op and not op["gaps"] and "memory" not in op
            and not op.get("extension") and not (op.get("lane_effect") or {}).get("mask")
            and not op["src"].startswith("const:") and ":in:" not in op["src"]
            and op["write_width"] == op["width"] == _width(result) and set(op["writes"]) == {_unit(result)}
        )

    def v(self, value):
        """值的显示名：沿纯复制回到最早的来源，其余保持原 ID。"""
        if value in self.alias:
            value = self._origin_value(value)
        return "#" + value[6:] if value.startswith("const:") else value

    def _origin_value(self, value):
        """复制链可能很长（直行代码里连续传送）。走过的每一环都记下最终来源，整体保持线性。"""
        chain = []
        while value in self.alias and value not in self.resolved and value not in chain:
            chain.append(value)
            value = self.alias[value]
        final = self.resolved.get(value, value)
        self.resolved.update(dict.fromkeys(chain, final))
        return final

    def line(self, text, kind, region=None, operations=(), events=(), values=(), blocks=()):
        self.lines.append({"n": len(self.lines) + 1, "text": text, "kind": kind, "region": region,
                           "operations": list(operations), "events": list(events),
                           "values": sorted(set(values), key=_key), "blocks": list(blocks)})

    @staticmethod
    def _pad(depth):
        return "  " * depth

    # 值与地址
    def _qualified(self, op, role):
        """按角色显示输入。内存操作数显示为加载；子寄存器或较窄的向量名注明实际读取的寄存器。"""
        value = op.get(role)
        if value is None:
            return "?"
        if op.get("loaded") and value == op["loaded"]:
            return f"load{op['accesses'][0]['width_bits']}[{self._address(op)}]"
        position = _ROLE_POSITION.get(role)
        name = (op["operands"][position].get("register") if position is not None and position < len(op["roles"])
                and op["roles"][position] == "read" and position < len(op["operands"]) else None)
        if name and name != _unit(value):
            # 子寄存器或较窄的向量名：写明实际读取的寄存器，并保留原值 ID 以便回查，不做复制归一化。
            text = f"{name}{{{value}}}"
        else:
            text = self.v(value)
        constant = op.get(role + "_constant")
        return text + (f"(={constant})" if type(constant) is int else "")

    def _address(self, op):
        memory = next((a for a in op["operands"] if a["kind"] == "memory"), {})
        memory = effective_address(memory, lea=op["kind"] == "address")
        symbol = memory.get("symbol") or {}
        # 位移取操作数上的偏移，没有时取符号自带的槽位偏移；隐式访存（压栈、出栈）只有操作上的偏移。
        offset = memory.get("offset", symbol.get("offset", 0)) if memory else op.get("offset", 0)
        text = _symbol(symbol) if symbol else str(offset) if offset else ""
        if offset and not symbol.get("offset") and symbol:
            text += f"{offset:+d}"
        base = memory.get("base") or (_unit(op["base"]) if op.get("base") and not memory else None)
        if base in SEGMENT_REGISTERS and memory.get("index"):
            text += f"({base}.base + {memory['index']})"
        else:
            if base:
                text += f"({base})"
            if memory.get("index"):
                text += f"({memory['index']})" + (f"*{memory['scale']}" if memory.get("scale", 1) != 1 else "")
        refs = [f"{_unit(op[role])}={self.v(op[role])}" for role in ("base", "index") if op.get(role) is not None]
        if not text and absolute_address(op):
            text = "0"
        return text + (":" + ",".join(refs) if refs else "")

    def _lhs(self, op):
        result = op["result"]
        return _unit(result) + (f".{op['write_width']}" if 0 < op["write_width"] < _width(result) else "")

    def _flag_in(self, op, flag):
        choices = op["reads"].get(flag) or []
        return self.v(choices[0]) if len(choices) == 1 else "{" + ",".join(self.v(c) for c in choices) + "}"

    def _count_branch(self, op):
        """计数递减仅在正文写一次。出边和正文都引用写后值，ZF 仍来自原定义。"""
        rule, code = COUNT_BRANCHES[op["opcode"]]
        if (set(op["reads"]) != set(rule.reads) or set(op["writes"]) != set(rule.writes)
                or op.get("width") != rule.width_bits or not all(op["reads"].values())
                or not all(op["writes"].values())):
            return "", "unknown counter predicate"
        before = self._flag_in(op, "CX")
        if not rule.writes:
            return "", f"low{rule.width_bits}({before}) == 0"
        after = self.v(op["writes"]["CX"])
        condition = f"{after} != 0"
        if code:
            condition += " && " + self._flag_condition(op, code)
        return f"{after} := sub.{rule.width_bits}({before}, #1); ", condition

    def _condition(self, op):
        """条件码显示为标志判别式，并按定义语句分组给出标志来源。单一定义的来源再给出判别含义。"""
        opcode = op["opcode"]
        code = opcode[5:] if opcode.startswith("CMOV") else opcode[3:] if opcode.startswith("SET") else opcode[1:]
        if opcode in COUNT_BRANCHES:
            return self._count_branch(op)[1]
        return self._flag_condition(op, code)

    def _flag_condition(self, op, code):
        flags = [flag for flag in FLAGS if flag in op["reads"]]
        text, used = CONDITIONS.get(code, (None, ()))
        if text is None or set(used) != set(flags):
            return ("on " + ",".join(flags)) if flags else code or "?"
        groups = {}
        for flag in used:
            choices = op["reads"].get(flag) or []
            # 合流时每个标志都可能来自不同路径，不得共用首个标志的来源。
            origin = choices[0].rsplit(":", 1)[0] if len(choices) == 1 else self._flag_in(op, flag)
            groups.setdefault(origin, []).append(flag)
        parts = []
        for origin, group in groups.items():
            parts.append(",".join(group) + "<=" + self._origin(origin, used, text))
        return text + " [" + "; ".join(parts) + "]"

    def _origin(self, origin, used, text):
        """标志定义语句的简写。来源是单一定义的整数测试、比较或有数据结果的运算时，说明判别含义。"""
        definition = self.by_id.get(origin)
        if not definition:
            return origin
        meaning = ""
        # 复合条件只展示完整判别式，单个标志的解释不能代表整个分支。
        if len(used) == 1 and not definition.get("gaps") and used[0] not in definition.get("preserved_flags", ()):
            flag = used[0]
            want_set = text in (f"{flag}==1", f"{flag}!=0")
            equal = "==" if want_set else "!="
            left, right = self._qualified(definition, "src"), self._qualified(definition, "src2")
            if definition["kind"] in ("test", "compare") and flag == "ZF":
                operand = right if definition["kind"] == "compare" else "0" if left == right and "?" not in left else None
                meaning = f"{left} {equal} {operand}" if operand is not None else f"({left} & {right}) {equal} 0"
            elif definition["kind"] == "compare" and flag == "CF":
                meaning = f"{left} <u {right}" if want_set else f"{left} >=u {right}"
            elif flag == "ZF" and definition["kind"] in _ZF_IS_RESULT and definition.get("result"):
                meaning = f"{definition['result']} {equal} 0"
        roles = ("src", "src2", "src3") if definition["kind"] == "ordered-string-index" else ("src", "src2")
        arguments = [self._qualified(definition, role) for role in roles if role in definition]
        return (f"{origin} {definition['opcode']}" + (f"({','.join(arguments)})" if arguments else "")
                + (f" => {meaning}" if meaning else ""))

    # 语句
    def _expression(self, op):
        """返回 (左侧, 右侧, 正文已写出的单元, 正文已表达的标志输入, 附加说明)；左侧为空时右侧就是整条正文。
        返回 None 表示不给公式。写出的标志不在这里列出，统一由 `_flags` 按是否有读者决定显示或省略。"""
        kind, width, memory = op["kind"], op["width"], op.get("memory")
        rmw = memory == "read-write" and not op.get("result")
        bits = op["accesses"][0]["width_bits"] if op.get("accesses") else 0
        data = {unit for unit in op["writes"] if unit not in FLAGS}
        src = self._qualified(op, "src")
        # 读改写时旧值是同一次访问读到的内存，结果写回原位置，不产生寄存器结果。
        old = f"load{bits}[{self._address(op)}]" if rmw else self._qualified(op, "old") if "old" in op else None
        written, flag_reads, extra = set(), set(), []
        lhs = None if rmw else self._lhs(op) if op.get("result") else None
        rhs = None
        if lhs and type(op.get("constant_result")) is int:
            # 引擎已证的常数结果，例如自异或清零。它定义的标志照常按是否有读者决定显示。
            lane = op.get("lane_bits") or 0
            suffix = f" {{i{lane} x{op['write_width'] // lane}}}" if lane and op["write_width"] % lane == 0 else ""
            return lhs, f"#{op['constant_result']}{suffix}", data, flag_reads, []
        if kind == "counter-read":
            env = op["runtime_read"]
            parts = ", ".join(f"{p['register']} := zext64({p['source']}[{p['lsb']}:{p['lsb'] + p['width']}])"
                              for p in env["parts"])
            return None, f"sample({op['opcode']}) {{ {parts} }}", data, flag_reads, ["requires " + env["requires"]]
        if kind == "cpu-register-read":
            env = op["runtime_read"]
            low, high = (part["register"] for part in env["parts"])
            return None, f"{low}, {high} := split32.lo_hi(read({env['source']}))", data, flag_reads, [
                "requires " + env["requires"] + (" via " + env["guard"]["branch"] if "guard" in env else "")]
        if kind == "tls-setup":
            return lhs, f"shared ? TLS.offset : {old}", data, flag_reads, []
        if kind == "tls-load":
            return lhs, f"load{bits}[TLS{op.get('offset', 0):+d}]", data, flag_reads, []
        if kind == "masked-load":
            lanes = op["lane_effect"]["lanes"]
            select = self._qualified(op, "src2")
            return lhs, (f"for lane i in [0,{lanes}): msb({select}[i]) ? "
                         f"load{bits}[{self._address(op)} + i*{bits // 8}] : #0"), data, flag_reads, []
        if kind in ("copy", "move") and memory in (None, "read"):
            extension = op.get("extension")
            rhs = (f"{'zext' if extension == 'zero' else 'sext'}.{width}->{op['write_width']}({src})"
                   if extension else src)
        elif kind == "address":
            # 符号立即数不访问内存。普通 LEA 仍需显示寄存器值与变址。
            symbol = next((a["symbol"] for a in op["operands"]
                           if a.get("kind") == "immediate" and a.get("symbol")), None)
            rhs = f"&{_symbol(symbol)}" if symbol else f"&mem[{self._address(op)}]"
        elif kind in _INFIX:
            rhs = "#0" if kind == "xor" and old == src else f"{old} {_INFIX[kind]} {src}"
        elif kind in _CARRY:
            symbol, flag = _CARRY[kind]
            flag_reads.add(flag)
            rhs = f"{old} {symbol} {src} {symbol} {self._flag_in(op, flag)}"
        elif kind in _SHIFT:
            rhs = f"{old} {_SHIFT[kind]} {src}"
        elif kind in ("rol", "ror"):
            rhs = f"{kind}.{width}({old}, {src})"
        elif kind == "rorx":
            rhs = f"ror.{width}({self._qualified(op, 'src2')}, {src})"
        elif kind in ("shld", "shrd"):
            rhs = f"{kind}.{width}({old}, {self._qualified(op, 'src2')}, {src})"
        elif kind in ("not", "neg"):
            rhs = f"{'~' if kind == 'not' else '-'}{old}"
        elif kind in _FUNCTION:
            # BSF/BSR 的零源路径可能保留旧目标，但实际扫描的始终是显式源。
            args = [self._qualified(op, role) for role in ("src", "src2") if role in op]
            rhs = f"{kind}.{width}({', '.join(args) if args else old or '?'})"
        elif kind == "andn":
            rhs = f"~{src} & {self._qualified(op, 'src2')}"
        elif kind in ("inc", "dec"):
            rhs = f"{old} {'+' if kind == 'inc' else '-'} 1"
        elif kind == "sign-extend-dx":
            written |= data
            return None, f"{self.v(op['writes']['DX'])}.{width} := sign({self._flag_in(op, 'AX')}.{width})", \
                written, flag_reads, []
        elif kind == "crc32c":
            rhs = f"crc32c.{width}({old}, {src})"
        elif kind == "carryless-mul":
            rhs = f"clmul.{width}({old}, {self._qualified(op, 'src2')}, {src})"
        elif kind in ("zero-extend", "sign-extend", "broadcast"):
            lane = op.get("lane_effect") or {}
            size = f"{lane.get('lane_bits', width)}b" + (f" x{lane['lanes']}" if lane.get("lanes") else "")
            source = f"{lane['source_lane_bits']}->" if lane.get("source_lane_bits") else ""
            name = {"zero-extend": "zext", "sign-extend": "sext"}.get(kind, "broadcast")
            rhs = f"{name}.{source}{size}({src})"
        elif kind in ("mul-wide", "mulx"):
            # 宽乘的低半和高半是两个结果。只有高半为零时 CF、OF 才清零；有人读这两个标志时写明。
            if "product_lo" not in op or "product_hi" not in op:
                return None
            unsigned = kind == "mulx" or op["opcode"].startswith("MUL")
            product = f"{self._qualified(op, 'multiplicand')} {'*u' if unsigned else '*s'} {src}"
            written |= data
            if kind == "mul-wide" and any(self.readers[op["writes"][flag]] for flag in ("CF", "OF") if flag in op["writes"]):
                extra = ["CF and OF are set exactly when the high half is nonzero"]
            return None, "; ".join(f"{_unit(op[key])} := {part}64({product})"
                                   for key, part in (("product_lo", "lo"), ("product_hi", "hi"))), written, flag_reads, extra
        elif kind in ("div", "idiv"):
            written |= data
            units = [unit for unit in op["writes"] if unit not in FLAGS]
            return None, f"{_pack(units)} := divmod.{'s' if kind == 'idiv' else 'u'}{width}(" + (
                "DX:AX" if "DX" in op["writes"] else "AX") + f", {src}) [{', '.join(units)}: quotient, remainder]", \
                written, flag_reads, []
        elif kind in ("bts", "btr"):
            rhs = f"{old} {'|' if kind == 'bts' else '& ~'} (1 << {src})"
        elif kind == "bit-test":
            return None, f"CF := ({self._qualified(op, 'src2')} >> {src}) & 1", written, flag_reads, []
        elif kind in ("set", "select"):
            condition = self._condition(op)
            flag_reads |= {flag for flag in op["reads"] if flag in FLAGS}
            if kind == "set" and memory == "write":
                return None, f"store{bits}[{self._address(op)}] := bool({condition})", data, flag_reads, extra
            rhs = condition if kind == "set" else f"{condition} ? {src} : {old}"
        elif kind == "clear-carry":
            return None, "CF := 0", written, flag_reads, []
        elif kind == "set-carry":
            return None, "CF := 1", written, flag_reads, []
        elif kind == "complement-carry":
            return None, f"CF := ~{self._flag_in(op, 'CF')}", written, flag_reads | {"CF"}, []
        elif kind in ("set-direction", "clear-direction"):
            return None, f"DF := {int(kind == 'set-direction')}", written | {"DF"}, flag_reads, []
        elif kind in ("adjust-stack", "push", "pop"):
            delta = stack_change(op)
            if delta is None:
                return None
            if kind == "adjust-stack":
                return None, f"SP := SP {delta:+d}", data, flag_reads, []
            if kind == "push":
                written |= data
                return None, f"store{bits}[{self._address(op)}] := {src}; SP := SP {delta:+d}", written, flag_reads, []
            written |= data
            rhs = f"load{bits}[{self._address(op)}]; SP := SP {delta:+d}"
        elif kind.startswith("packed-") and lhs and op.get("lane_effect", {}).get("operation", "").removeprefix("packed-") in _PACKED:
            name = op["lane_effect"]["operation"].removeprefix("packed-")
            if name == "and-not":
                # 取反的是规范左源（SSE 旧目的，AVX 第二个输入）。不从 old/src 猜测缺失的源序。
                effect = op["lane_effect"]
                if effect.get("mask") or not op.get("lhs") or not op.get("rhs"):
                    return None
                if op.get("accesses") and (effect.get("source_order") != [1, 0] or op.get("loaded") != op["rhs"]):
                    return None
                left, right = "~" + self._qualified(op, "lhs"), self._qualified(op, "rhs")
            else:
                left = self._qualified(op, "lhs") if "lhs" in op else old
                right = self._qualified(op, "rhs") if "rhs" in op else src
            lane = op.get("lane_bits") or op["lane_effect"].get("lane_bits") or 0
            suffix = f" {{i{lane} x{op['write_width'] // lane}}}" if lane and op["write_width"] % lane == 0 else ""
            written |= data
            rhs = (f"{_PACKED[name]}({left}){suffix}" if _PACKED[name] in ("~", "abs")
                   else f"{left} {_PACKED[name]} {right}{suffix}")
        elif kind in ("zero-upper", "zero-all-vectors"):
            written |= data
            return None, f"{kind} {_pack(data)}", written, flag_reads, []
        elif kind in ("atomic-exchange", "exchange-add", "compare-exchange"):
            if not lhs or "src" not in op or (kind == "compare-exchange" and old is None):
                return None
            extra.append("events " + ", ".join(event["id"] for event in op["events"]))
            if width == 16:
                extra.append("preserve high 48 bits")
            elif width == 8:
                extra.append("preserve high bits")
            elif width == 32:
                extra.append("zero upper 32 bits" if kind != "compare-exchange"
                             else "preserve upper AX on success, zero upper AX on failure")
            location = f"mem[{self._address(op)}]"
            if kind == "atomic-exchange":
                return lhs, f"atomic_exchange{bits}({location}, {src})", data, flag_reads, extra
            prefix = "locked_" if op.get("prefix_event") else ""
            if kind == "exchange-add":
                extra.append("store low bits of sum, set flags from sum")
                return lhs, f"{prefix}fetch_add{bits}({location}, {src})", data, flag_reads, extra
            extra.append(f"flags from {old} - previous, store new value only if ZF")
            return lhs, f"{prefix}compare_exchange_old{bits}({location}, {old}, {src})", data, flag_reads, extra
        elif kind == "exchange" and len(op["writes"]) == 2:
            written |= data
            first, second = sorted(op["writes"])
            return None, f"{first}, {second} := swap({self._flag_in(op, first)}, {self._flag_in(op, second)})", \
                written, flag_reads, []
        if rhs is None:
            # 引擎已归类、这里不给公式的运算：按类别名列出输入和旧值，不补语义。
            if lhs is None or kind in ("opaque", "formula-unknown"):
                return None
            lane = op.get("lane_effect") or {}
            order = lane.get("source_order")
            unit_bits = op.get("lane_bits") or (lane.get("lane_bits") if order else None)
            size = f".{unit_bits}b" if unit_bits else ""
            if size and lane.get("lanes"):
                size += f" x{lane['lanes']}"
            args = {i: self._qualified(op, role) for role, i in _ROLE_POSITION.items() if role in op}
            if old is not None:
                args[lane.get("output", -1)] = "old=" + old
            # 操作数仍按 Go 位置编号。只用完整的计算顺序投影，缺项时保留原有来源。
            positions = order if order and set(order) == args.keys() else args
            rhs = f"{kind}{size}({', '.join(args[i] for i in positions)})"
            written |= data
        if rmw:
            # 同一次读改写的读和写是两个有序事件，与 dataflow 的事件 ID 一一对应。
            extra = [f"events {', '.join(event['id'] for event in op.get('events', ()))}"] + extra
            return None, f"mem{bits}[{self._address(op)}] := ({rhs})", written, flag_reads, extra
        return lhs, rhs, written, flag_reads, extra

    def _ordered_index(self, op):
        """显式长度比较只在物理窗口内逐元素核对。空比较为真，空掩码返回容量。"""
        spec = op["string_index"]
        count, width = spec["count"], spec["element_bits"]
        a, b = (self.v(spec[key]) for key in ("length_a", "length_b"))
        first, second = self._qualified(op, "src3"), self._qualified(op, "src2")
        return (f"ordered-string-index.{width}(A={first}, B={second}, "
                f"a=min({count}, abs(s32({a}))), b=min({count}, abs(s32({b})))) "
                f"M[j] := all(j+k<b && A[k]==B[j+k], 0<=k<min(a,{count}-j)), 0<=j<{count} ; "
                f"{op['writes']['CX']} := zext32(M==0 ? {count} : {spec['select']}_set_index(M)) ; "
                f"CF=M!=0, ZF=b<{count}, SF=a<{count}, OF=M[0], AF=PF=0")

    def _structural(self, op):
        """按原操作列出输入输出，不补公式。类别没有公式或结构未知时都走这里。"""
        covered, args = set(), []
        for role in ("src", "src2", "src3", "old"):
            if op.get(role) is not None:
                args.append(f"{role}={self._qualified(op, role)}")
                covered.add(_unit(op[role]))
        args += [f"{unit}={self._flag_in(op, unit)}" for unit in sorted(op["reads"]) if unit not in covered and unit not in FLAGS]
        undefined = set(op.get("undefined_flags", ()))
        outs = [unit + ("?" if unit in undefined else "")
                + (f".{op['write_width']}" if unit not in FLAGS and 0 < op["write_width"] < _width(value) else "")
                + f"={self.v(value)}" for unit, value in sorted(op["writes"].items())]
        kind = op["kind"]
        if kind == "opaque":
            # 结构未知：引擎按全部单元展开读写，这里只说明范围，不逐个列出。
            return (f"unknown {op['opcode']}  effects not modelled, may read or write any of {_pack(op['reads'])}"
                    f" and write {_pack(op['writes'])}")
        name = {"opaque": f"unknown {op['opcode']}",
                "formula-unknown": f"{op['opcode']} formula unknown"}.get(kind, f"op:{kind}")
        return f"{name}({_list(args)}) -> {_list(outs) or 'nothing'}"

    def _flags(self, op, shown, undefined):
        """仍被读取的标志写入。没有读者且控制流已核对时省略；未核对时按名字全部列出。"""
        live, unread = {}, []
        for flag in FLAGS:
            value = op["writes"].get(flag)
            if value is None or flag in shown:
                continue
            if not self.readers[value]:
                if self.trusted:
                    self.stats["dead_flags_omitted"] += 1
                else:
                    unread.append(flag + ("?" if flag in undefined else ""))
                continue
            passed = flag in op.get("preserved_flags", ())
            live.setdefault((tuple(sorted(self.readers[value])), flag in undefined, passed), []).append(flag)
        notes = []
        for (readers, undefined_now, passed), group in live.items():
            self.stats["flag_writes_shown"] += len(group)
            notes.append(",".join(group) + ":=" + op["id"] +":{" + ",".join(group) + "}" + (" undefined" if undefined_now else "")
                         + (f" (passes {self._flag_in(op, group[0])})" if passed else "") + (f" -> {_list(readers)}" if readers else ""))
        if unread:
            self.stats["flag_writes_shown"] += len(unread)
            notes.append("unread flags " + ",".join(unread))
        return notes

    def _sink(self, op):
        notes = []
        if op["id"] in self.returns:
            notes.append(f"abi-return {self.returns[op['id']]['result']}")
        for item, label in ((self.stores.get(op["id"]), "state-write"), (self.data_reads.get(op["id"]), "read")):
            if item:
                origin, through = item.get("origin") or {}, item.get("through_param")
                through_list = store_params(item)
                via = through or ",".join(through_list)
                parts = [f"via {via}" if via else "", f"origin {origin.get('kind') or 'unknown'}"]
                expected_candidates = [through] if through else through_list
                parts.append("candidates " + ",".join(origin["candidates"])
                             if origin.get("candidates") and origin["candidates"] != expected_candidates else "")
                parts.append("symbol " + _symbol(origin["symbol"]) if origin.get("symbol") else "")
                parts += [name for name in ("ambiguous", "indirect") if origin.get(name)]
                if origin.get("offsets"):
                    parts.append("offsets " + _list(map(str, origin["offsets"])))
                known = {"kind", "candidates", "symbol", "ambiguous", "indirect", "offsets", "offset"}
                parts += [f"{key}={_json(value)}" for key, value in sorted(origin.items()) if key not in known]
                notes.append(label + " " + " ".join(part for part in parts if part))
        if op["id"] in self.stack:
            item = self.stack[op["id"]]
            low, high = item.get("offset_min", item.get("offset")), item.get("offset_max", item.get("offset"))
            span = f"frame[{low}..{high + item['width_bits'] // 8})" if low is not None else f"width {item['width_bits']}"
            notes.append("stack-local " + span + (f" SP after call {item['sp_after_call']}" if item.get("sp_after_call") else ""))
        return notes

    def _call(self, op, notes):
        symbol = next((a.get("symbol") for a in op["operands"] if a.get("symbol")), None)
        notes.append("may read any of " + _pack(op["reads"]))
        notes.append("may write any of " + _pack(unit for unit in op["writes"] if unit not in FLAGS) + " and every flag")
        if op.get("loaded") and op["operands"][0].get("indirect"):
            return "call " + self._qualified(op, "loaded")
        return "call " + (_symbol(symbol) if symbol else "<indirect>")

    def _repeat(self, op, notes):
        repeat = op.get("repeat") or {}
        if op["kind"] == "repeat-scan":
            text = (f"{op['kind']} {repeat.get('element_bits')}-bit: compare dst[{self.v(op.get('destination'))}] with "
                    f"src={self.v(op.get('source'))}, count {self.v(op.get('count'))}, direction DF={self.v(op.get('direction'))}")
            if repeat.get("stops_on_zf_zero"):
                notes.append("stops when ZF==0")
        else:
            text = (f"{op['kind']} {repeat.get('element_bits')}-bit: dst[{self.v(op.get('destination'))}] := "
                    f"src[{self.v(op.get('source'))}], count {self.v(op.get('count'))}, direction DF={self.v(op.get('direction'))}")
        notes.append("zero count skips access" if repeat.get("zero_count_skips_access") else "zero count still accesses")
        if repeat.get("partial_completion_on_fault"):
            notes.append("may stop partway on a fault")
        if op.get("prefix_event"):
            notes.append(f"prefix {op['prefix_event']}")
        notes.append(f"memory {op['memory']}" if op.get("memory") else "memory range follows the count")
        return text

    def _target(self, block, *kinds):
        for edge in self.succ[block]:
            if edge["kind"] in kinds:
                if edge.get("to"):
                    return edge["to"]
                if edge.get("unresolved_reason"):
                    return f"?({edge['unresolved_reason']})"
                return re.sub(r"\s+", "", edge.get("target") or "") or "?"
        return None

    def _edge(self, edge):
        """控制边的终点：块名、外部符号，或带原因的未解析目标。"""
        kind, target = edge["kind"], edge.get("to")
        if target:
            return f"{target}({kind})"
        if edge.get("unresolved_reason"):
            return f"?({kind}: {edge['unresolved_reason']})"
        name = re.sub(r"\s+", "", edge.get("target") or "")
        return f"{name}({kind})" if name else kind

    def _compare(self, op, expression, shown):
        """比较和测试没有数据结果，被读取的标志就是正文；没有读者的标志按死标志省略。"""
        notes = self._flags(op, set(), set(op.get("undefined_flags", ())))
        shown |= {flag for flag in FLAGS if flag in op["writes"]}
        return expression + ("; " + "; ".join(notes) if notes else "  [no flag is read]")

    def _notes(self, op, shown, flag_reads, lane_shown):
        """正文之后用分号分开的说明：缺口、陷阱、标志、通道、站点、写点和跨界使用。"""
        notes = ["gap " + reason for reason in dict.fromkeys([*op["gaps"], *self.op_gaps.get(op["id"], ())])]
        if op.get("traps") and op["kind"] != "terminal-trap":
            notes.append("may trap " + ", ".join(op["traps"]))
        if op.get("result_requires_nonzero"):
            notes.append("result valid only if source != 0")
        if op.get("zero_write"):
            notes.append(f"source == 0 replaced by #{op['zero_value']} at {op['zero_write']}")
        if op.get("nonzero_guards"):
            notes.append("source != 0 proven by branches " + ", ".join(op["nonzero_guards"]))
        if nt_order := op.get("non_temporal_ordering"):
            notes.append("non-temporal store fenced before exit by " + ", ".join(nt_order["fenced_by"]))
        notes += self._flags(op, shown, set(op.get("undefined_flags", ())))
        notes += [f"{flag} unknown here" for flag in op.get("unknown_flags", ())]
        if op.get("undefined_flag_inputs"):
            notes.append("reads undefined " + ",".join(op["undefined_flag_inputs"]))
        notes += [f"in {flag}={self._flag_in(op, flag)}"
                  for flag in (*FLAGS, "DF") if flag in op["reads"] and flag not in flag_reads]
        lane = op.get("lane_effect")
        if lane:
            access = op["accesses"][0]["width_bits"] if op.get("accesses") else None
            implied = _LANE_KEYS | {"source_lane_bits", "memory_lane_bits"} if op["kind"] in (
                "zero-extend", "sign-extend", "truncate", "broadcast") else _LANE_KEYS
            extra = {key: value for key, value in lane.items()
                     if key not in implied and not (key == "access_bits" and value in (access, op["write_width"]))}
            infix = op["kind"].startswith("packed-") and lane.get("operation", "").removeprefix("packed-") in _PACKED
            typed = "lane_bits" in op and op["kind"] not in ("copy", "move") and not infix and not lane_shown
            if extra or typed:
                notes.append((f"lane {op['lane_bits']} bits x {lane.get('lanes', '?')}" if typed else "lane")
                             + (" " + _json(extra) if extra else ""))
        notes += [f"also writes {unit}={self.v(op['writes'][unit])}"
                  for unit in sorted(op["writes"]) if unit not in FLAGS and unit not in shown]
        sites = list(dict.fromkeys(f"{fact['id']}[{fact['level']}]" for fact in self.sites.get(op["id"], ())))
        if sites:
            notes.append("site " + _list(sites))
        notes += self._sink(op)
        if op.get("encoding_evidence"):
            notes.append("encoding " + _json(op["encoding_evidence"]))
        return notes

    def statement(self, op):
        """返回 (正文, 说明, 正文已写出的单元, 正文已表达的标志输入)。异常也落成一条显式语句，不丢操作。"""
        kind, shown, flag_reads = op["kind"], set(), set()
        notes, expression = [], None
        bits = op["accesses"][0]["width_bits"] if op.get("accesses") else 0
        try:
            expression = self._expression(op)
            if kind == "branch":
                taken = self._target(op["block"], "taken", "unresolved")
                fall = self._target(op["block"], "fallthrough")
                if op["opcode"] in COUNT_BRANCHES:
                    update, test = self._count_branch(op)
                    if update:
                        shown.add("CX")
                else:
                    update, test = "", self._condition(op)
                body = update + f"if {test} goto {taken or '?'}" + (f" else {fall}" if fall else "")
                flag_reads |= set(op["reads"])
            elif kind == "jump":
                body = "goto " + (self._target(op["block"], "jump", "unresolved", "next") or "?")
            elif kind == "terminal-trap":
                body = "trap " + ", ".join(op["traps"])
                notes.append(f"{op['opcode']} does not return")
            elif kind == "return":
                body = "ret"
            elif kind == "call":
                body = self._call(op, notes)
                shown |= set(op["writes"])
                flag_reads |= {flag for flag in op["reads"] if flag in FLAGS}
            elif op.get("repeat"):
                body = self._repeat(op, notes)
                flag_reads.add("DF")
                shown |= set(op["writes"])
            elif kind == "string-copy":
                body = (f"string-copy {op['width']}-bit: dst[{self.v(op.get('destination'))}] := "
                        f"src[{self.v(op.get('source'))}], direction DF={self.v(op.get('direction'))}")
                flag_reads.add("DF")
                shown |= set(op["writes"])
            elif kind == "prefetch":
                body = f"prefetch[{self._address(op)}]"
            elif kind in ("nop", "pause", "lock-prefix", "repeat-prefix") or kind in MEMORY_ORDERING:
                body = kind
                if order := op.get("memory_ordering"):
                    notes.append(f"if executed: global visibility [{', '.join(order['before'])}] before "
                                 f"-> [{', '.join(order['after'])}] after")
            elif kind == "ordered-string-index":
                body = self._ordered_index(op)
                shown.add("CX")
            elif kind in _COMPARE:
                body = self._compare(
                    op, f"{kind}.{op['width']}({self._qualified(op, 'src')}, {self._qualified(op, 'src2')})", shown)
            elif op.get("memory") == "write" and not (expression and expression[0] is None):
                if "src" in op:
                    body = f"store{bits}[{self._address(op)}] := {self._qualified(op, 'src')}"
                    shown |= set(op["writes"])
                else:
                    body = self._structural(op)
                    shown |= set(op["writes"])
                    self.stats["structural"] += 1
            elif expression:
                shown |= expression[2]
                flag_reads |= expression[3]
                notes += expression[4]
                body = expression[1] if expression[0] is None else f"{expression[0]} := {expression[1]}"
                if expression[0] is not None:
                    shown.add(_unit(op["result"]))
            else:
                body = self._structural(op)
                shown |= {unit for unit in op["writes"] if kind != "opaque" or unit not in FLAGS}
                self.stats["structural"] += 1
            typed = bool(expression and expression[0] is not None and "lane_bits" in op
                         and op["kind"] not in ("opaque", "formula-unknown"))
            notes += self._notes(op, shown, flag_reads, typed)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            body, notes = self._structural(op), [f"projection-error {type(exc).__name__}: {exc}"]
            shown |= set(op["writes"])
            self.stats["errors"] += 1
        return body, notes, shown, flag_reads

    def _macro(self, op):
        """宏实例的来源：模板定义、调用位置、实参和本次调用覆盖的指令范围。"""
        call = self.calls.get(op.get("macro_id"))
        if call is None:
            return f"macro {op['macro_id']} origin record missing" if op.get("macro_id") else None
        template = self.templates.get(call.get("template")) or {}
        text = f"macro {call['id']}" + (f" {template.get('name')}" if template.get("name") else "")
        if template:
            text += f"  def {template.get('file')}:{template.get('line')} v{template.get('version')}"
        text += f"  call {call.get('file')}:{call.get('line')} c{call.get('column')}"
        if call.get("arguments"):
            text += "  args " + " ".join(f"{item.get('parameter')}={item.get('value')}" for item in call["arguments"])
        text += f"  range {_short(call.get('first'))}..{_short(call.get('last'))} ({call.get('count')} ops)"
        if call.get("attribution") and call["attribution"] != "direct":
            text += f"  attribution {call['attribution']}"
        if call.get("inner"):
            text += "  inner " + ",".join(call["inner"])
        return text

    def _oid_key(self, oid):
        return _key(oid + ":x")

    def _container(self, blocks, loops, depth, region):
        """按程序顺序输出直接成员块和嵌套循环。每个块只属于最内层包含它的区域。"""
        items = [(_number(block), False, block) for block in blocks]
        items += [(_number(loop["header"]), True, loop) for loop in loops]
        for _, is_loop, item in sorted(items, key=lambda entry: (entry[0], entry[1])):
            if is_loop:
                self._loop(item, depth)
            else:
                self._block(item, depth, region)

    def _block(self, block, depth, region):
        pad = self._pad(depth)
        roles = [name for name, on in (("entry", block == self.entry), ("exit", block in self.exits)) if on]
        preds = ", ".join(f"{edge['from']}({edge['kind']})" for edge in self.pred[block]) or "entry"
        head = f"{pad}{'/'.join(roles) or 'block'} {block}  <- {preds}  -> " + (
            ", ".join(self._edge(edge) for edge in self.succ[block]) or "none")
        guards = sorted({("" if self.kinds.get((guard["from"].split("/")[0], guard["via"])) != "fallthrough" else "!")
                         + guard["from"] for guard in self.guards.get(block, ())
                         if guard["from"].split("/")[0] != block})
        if guards:
            head += "  guard " + ",".join(guards)
        observable = self.fn.get("observable") or {}
        notes = [f"gap {gap['reason']} (line {gap.get('line')})" for gap in self.block_gaps.get(block, ())]
        notes += [f"exit {item['instruction']} missing {','.join(item['missing']) or 'none'}"
                  for item in observable.get("exits") or () if item["instruction"].split("/")[0] == block]
        notes += [f"tail exit {oid}" for oid in observable.get("tail_exits") or () if oid.split("/")[0] == block]
        self.line(head + ("  ; " + "; ".join(notes) if notes else ""), "block", region, blocks=[block])
        # 块入口的合流值列出全部来源。循环头上的携带值改由 carried 行给出初值与回边来源。
        carried = self.carried if block in self.direct else set()
        for merged in sorted({merged for op in self.in_block[block] for merged in op.get("merged", ())
                              if merged.startswith(block + ":in:")}, key=_key):
            if merged.split(":")[-1] in carried:
                continue
            choices = sorted(self.merged[merged], key=_key)
            sources = sorted({edge["from"] for edge in self.pred[block]} | ({"entry"} if block == self.entry else set()))
            self.line(f"{pad}  merge {merged} = {{{_list(self.v(c) for c in choices)}}}  from {_list(sources)}",
                      "merge", region, values=choices, blocks=[block])
        macro = object()
        for op in self.in_block[block]:
            macro_id = op.get("macro_id")
            # 同一宏实例连续覆盖的操作只印一次来源行，被跳过的行原本也不会输出。
            if macro_id is not None and macro_id != macro:
                origin = self._macro(op)
                if origin is not None:
                    self.line(f"{pad}  {origin}", "macro", region, blocks=[block])
            macro = macro_id
            body, notes, _, _ = self.statement(op)
            for table, ref in self.table_refs.get(op["id"], ()):
                start, width = ref["offset"], (ref["width_bits"] or 0) // 8
                # 只在读取范围完整落在表内时给字节；越界或负偏移的读取不知道实际内容，不能切片冒充。
                if 0 <= start and 0 < width and start + width <= table["size"]:
                    chunk = (table["hex"] if not start and width == table["size"]
                             else table["hex"][start * 2:(start + width) * 2])
                    notes.append(f"table {table['symbol']}+{start} = {chunk}")
            values = [value for choices in op["reads"].values() for value in choices]
            values += list(op["writes"].values()) + [op[key] for key in ("result", "loaded", "store") if op.get(key)]
            self.line(f"{pad}  {op['id']}  L{op['line']} {op['opcode']}  {body}" + ("  ; " + "; ".join(notes) if notes else ""),
                      "statement", region, [op["id"]], [event["id"] for event in op.get("events", ())], values)

    def _loop_summary(self, rid):
        opt = self.fn.get("optimization") or {}
        role_row = next((r for r in opt.get("loop_roles") or () if r.get("region_id") == rid), None)
        strides = [s for s in opt.get("memory_strides") or () if s.get("loop_id") == rid]
        hint = next((h for h in opt.get("unroll_hints") or () if h.get("loop_id") == rid), None)
        tags = []
        if role_row and role_row.get("role"):
            tags.append(f"role={role_row['role']}")
        if strides:
            first = strides[0]
            low, high = first.get("step_range") or (first["step_bytes"],) * 2
            tags.append(f"stride={low}-{high}B" if high != low else f"stride={low}B")
        if hint and (hint.get("factor") or 1) > 1:
            tags.append(f"unroll={hint['factor']}x")
        return f"  [{' '.join(tags)}]" if tags else ""

    def _loop(self, loop, depth):
        header, rid, pad = loop["header"], "loop-" + loop["header"], self._pad(depth)
        direct = self.direct[header]
        nested = ["loop-" + child["header"] for child in self.children[header]]
        suffix = self._loop_summary(rid)
        self.line(f"{pad}loop {rid}  header {header}  direct {','.join(direct) or 'none'}  nested {','.join(nested) or 'none'}{suffix}",
                  "loop", rid, blocks=direct)
        source = loop.get("source") or {}
        if source:
            self.line(f"{pad}  source {source.get('file')}:{source.get('first_line')}-{source.get('last_line')}",
                      "loop", rid, blocks=direct)
        enters = [f"{edge.get('from') or 'entry'}->{edge['to']} ({edge['kind']})" for edge in loop.get("entries") or ()
                  if edge.get("from") not in loop["blocks"]]
        self.line(f"{pad}  in   {_list(enters) or 'none'}", "loop", rid, blocks=direct)
        outs = [self._exit_text(edge) for edge in loop.get("exits") or ()]
        if outs:
            self.line(f"{pad}  out  {_list(outs)}", "loop", rid, blocks=direct)
        backs = [f"{edge['from']}->{edge['to']}" for edge in loop.get("back_edges") or ()]
        if backs:
            self.line(f"{pad}  back {_list(backs)}", "loop", rid, blocks=direct)
        self.carried = set(loop.get("loop_carried") or ())
        for text, values in self._carried(loop):
            self.line(f"{pad}  {text}", "carried", rid, values=values, blocks=direct)
        risks = self._risks(direct)
        if risks:
            self.line(f"{pad}  risks {risks}", "risks", rid, blocks=direct)
        self._container(direct, self.children[header], depth + 1, rid)

    def _exit_text(self, edge):
        """区域的出口边。条件出口给出所依赖的分支和判别式。"""
        text = self._edge(edge)
        last = self.last.get(edge["from"])
        if last is not None and last["kind"] == "branch" and edge["kind"] in ("taken", "fallthrough"):
            return text + f" at {last['id']}: " + (
                f"if {self._condition(last)}" if edge["kind"] == "taken" else f"unless {self._condition(last)}")
        return text

    def _dep_index(self):
        """循环携带值查询的反向索引：单元到读取、写入、合流与寻址来源。首次分析循环时构建一次，
        无循环的函数不构建。各列表沿用操作的全局顺序，按块过滤后顺序与逐次扫描一致。"""
        if self.dependencies is None:
            readers, writers, merges, addressers = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
            memory_writers = []
            for op in self.ops:
                for unit in op["reads"]:
                    readers[unit].append(op)
                for unit in op["writes"]:
                    writers[unit].append(op)
                for merged in op.get("merged", ()):
                    # 携带单元是寄存器名或标志，不含冒号，最后一个冒号后的单元即原文的 endswith 判定。
                    merges[merged.rsplit(":", 1)[-1]].append((op["block"], merged))
                for role in ("base", "index"):
                    value = op.get(role)
                    if value is not None:
                        addressers[value].append(op)
                if op["kind"] == "call" or op.get("memory") not in (None, "read", "prefetch"):
                    memory_writers.append(op)
            self.dependencies = (readers, writers, merges, addressers, memory_writers)
        return self.dependencies

    def _carried(self, loop):
        """循环携带值的来源：循环外的到达定义是初值，循环内的写入沿回边回来。步进和初值都已证时才写归纳。"""
        if not loop.get("loop_carried"):
            return []
        readers, writers, merges, _, memory_writers = self._dep_index()
        blocks = set(loop["blocks"])
        rows = []
        for unit in loop["loop_carried"]:
            if unit == "@memory":
                touched = [op["id"] for op in memory_writers if op["block"] in blocks]
                rows.append((f"carried @memory  init entry  next {_list(touched) or 'none'}", []))
                continue
            seen = set()
            for op in readers.get(unit, ()):
                if op["block"] in blocks:
                    seen.update(op["reads"][unit])
            values = set(seen)
            for block, merged in merges.get(unit, ()):
                if block in blocks:
                    values.add(merged)
            inside = [op for op in writers.get(unit, ()) if op["block"] in blocks]
            defined = {op["writes"][unit] for op in inside}
            init = sorted(seen - defined, key=_key)
            values |= defined
            text = (f"carried {unit}  init {_list(self._describe(v) for v in init) or 'none'}"
                    f"  next {_list(self.v(w['writes'][unit]) for w in inside) or 'none'}")
            if len(init) == 1 and len(inside) == 1:
                text += self._step(inside[0], init[0], unit)
            uses = self._uses(blocks, unit, values, unit in (loop.get("live_out") or ()))
            if uses:
                text += "  use " + uses
            rows.append((text, sorted(values, key=_key)))
        return rows

    def _step(self, writer, init, unit):
        """步进的写入必须以循环携带值自身为旧值，才算归纳或累加关系。"""
        # 累加或步进的输入：两操作数形式是旧目的值，三操作数形式是作为目的的 lhs。
        old = writer.get("lhs", writer.get("old"))
        if old is None or writer.get("memory") == "read-write":
            return ""
        result = writer["writes"][unit]
        choices = set(writer.get("merged", {}).get(old, (old,)))
        if result not in choices or not choices <= {init, result}:
            return ""
        expression = self._expression(writer)
        if not expression:
            return ""
        kind, step = writer["kind"], None
        if kind in ("inc", "dec"):
            step = 1 if kind == "inc" else -1
        elif kind in ("add", "sub") and str(writer.get("src", "")).startswith("const:"):
            step = int(writer["src"][6:]) * (1 if kind == "add" else -1)
        if step is not None:
            return f"  induction step {step:+d}"
        if old in expression[1]:
            return "  " + ("accumulate: next = " if kind in _ARITHMETIC else "next = ") + expression[1]
        return ""

    def _describe(self, value):
        op = self.by_id.get(value.rsplit(":", 1)[0])
        if op and type(op.get("constant_result")) is int:
            return f"{value} = {op['constant_result']}"
        if op and str(op.get("src", "")).startswith("const:"):
            return f"{value} = {op['src'][6:]}"
        return value

    def _uses(self, blocks, unit, values, live_out):
        """携带值在循环里的用途：寻址、数据运算，或只在出口之后使用。"""
        readers, _, _, addressers, _ = self._dep_index()
        address = {op["id"] for value in values for op in addressers.get(value, ())
                   if op["block"] in blocks}
        data = sorted({op["id"] for op in readers.get(unit, ()) if op["block"] in blocks
                       and op["id"] not in address
                       and any(value in values for value in op["reads"][unit])}, key=self._oid_key)
        parts = []
        if address:
            parts.append("addressing " + _list(sorted(address, key=self._oid_key)))
        if data:
            parts.append("data " + _list(data))
        if live_out:
            parts.append("live-out")
        return ", ".join(parts)

    def _risks(self, blocks):
        """区域的直接成员里需要单独实现或核对的事件。"""
        body = [op for block in blocks for op in self.in_block.get(block, ())]
        ids = {op["id"] for op in body}
        ordering = {"memory-ordering-barrier", "non-temporal-store-requires-ordering"}
        groups = (
            ("calls", [op["id"] for op in body if op["kind"] == "call"]),
            ("traps", [op["id"] for op in body if op.get("traps")]),
            ("barriers", [op["id"] for op in body if op["kind"] in MEMORY_ORDERING or ordering & set(op["gaps"])]),
            ("unknown", [op["id"] for op in body if op["gaps"] and op["kind"] != "call"]),
            ("state-writes", [oid for oid in self.stores if oid in ids]),
            ("abi-returns", [oid for oid in self.returns if oid in ids]),
            ("unresolved-control", [f"{block}:{gap['reason']}" for block in blocks for gap in self.block_gaps.get(block, ())]),
        )
        return "; ".join(f"{name} {_list(items)}" for name, items in groups if items)

    def _function(self):
        """函数头：身份、宿主签名、帧、规模、标志省略口径、出口返回情况和函数级缺口。"""
        fn, region = self.fn, "function"
        host, frame = fn.get("go_host") or {}, fn.get("frame") or {}
        self.line("function " + fn["function_id"], "function", region)
        where = f"{fn.get('file')}:{fn.get('line')}" if fn.get("file") else "-"
        place = f"{host['file']}:{host['line']}" if host.get("line") else host.get("file", "")
        self.line(f"symbol {fn.get('symbol')}  file {where}  host {place} {host.get('signature') or 'undeclared'}",
                  "function", region)
        params = ", ".join(f"{item['name']}+{item['offset']}(FP) {item.get('type', '')}".rstrip()
                           for item in frame.get("params") or ())
        results = ", ".join(f"{item['name']} {item.get('size', 0) * 8} bits {item.get('type', '')}".rstrip()
                            for item in frame.get("results") or ())
        self.line(f"frame {fn.get('text_frame') or '?'} {'complete' if frame.get('complete') else 'incomplete-or-missing'}"
                  f"  flags {','.join(fn.get('text_flags') or ()) or '-'}  params [{params}]  results [{results}]",
                  "function", region)
        if self.templates or self.calls:
            self.line(f"macros {len(self.templates)} templates, {len(self.calls)} calls"
                      + ("  incomplete" if fn.get("macro_incomplete") else ""), "function", region)
        self.line(f"ops {len(self.ops)}  blocks {len(self.reach)}  loops {len(self.direct)}"
                  f"  gaps {len(self.gaps)}  status {'partial' if self.gaps else 'complete'}", "function", region)
        self.line("flag writes without a reader are omitted" if self.trusted else
                  "every flag write is shown: unresolved control flow or tail jump in " + ",".join(self.unchecked),
                  "function", region, blocks=self.unchecked)
        observable = fn.get("observable") or {}
        exits = ", ".join(f"{item['instruction']} missing {','.join(item['missing']) or 'none'}"
                          for item in observable.get("exits") or ()) or "none"
        verdict = {True: "yes", False: "no", None: "not checked"}[observable.get("all_exits_return")]
        oversized = ", ".join(f"{item['instruction']} writes {item['width_bits']} bits into "
                              f"{item['result']} ({item['slot_bits']} bits)" for item in observable.get("oversized") or ())
        self.line(f"exits returning all results: {verdict}  normal exits [{exits}]"
                  f"  tail exits {_list(observable.get('tail_exits') or ()) or 'none'}"
                  + (f"  oversized {oversized}" if oversized else ""), "function", region)
        for item in fn.get("gc_pointer_writes") or ():
            fields = " ".join(f"{field.get('param')}+{field.get('store_offset')} ({field.get('certainty')})"
                              for field in item.get("fields") or ())
            self.line(f"gc-pointer-write L{item.get('line')} {item.get('op')} {fields}", "risk", region)
        opt = fn.get("optimization") or {}
        guaranteed = (opt.get("go_preconditions") or {}).get("guaranteed") or ()
        if guaranteed:
            self.line("preconditions " + _list(guaranteed), "note", region)
        alias_risks = opt.get("alias_risks") or ()
        if alias_risks:
            items = [f"{item['written_param']} vs {','.join(item['other_params'])}" for item in alias_risks]
            self.line("alias-risks " + _list(items), "risk", region)
        for table in fn.get("data_tables") or ():
            views = " ".join(f"{key} [{','.join(str(v) for v in table[key])}]" for key in ("u8", "u16", "u32", "u64") if key in table)
            refs = ",".join(f"{ref['op']}+{ref['offset']}/{ref['width_bits']}b" for ref in table["refs"])
            self.line(f"data-table {table['symbol']} {table['size']}B hex {table['hex']} {views} refs {refs}", "note", region)
        for gap in self.open:
            detail = " ".join(f"{key}={value}" for key, value in sorted(gap.items()) if key not in ("reason", "traps"))
            self.line("open " + gap["reason"] + (f" {detail}" if detail else ""), "gap", region)

    def run(self):
        self._function()
        self._container(self.top, self.children.get(None, ()), 1, "function")
        lost = sorted(set(self.by_id) - {oid for line in self.lines for oid in line["operations"]}, key=self._oid_key)
        if lost:
            self.line("unprojected " + _list(lost), "note", "function", operations=lost)
            self.stats["unprojected"] = len(lost)
        return View("\n".join(line["text"] for line in self.lines) + "\n", self.lines, dict(self.stats))


def project(function, ops, edges, regions, gaps, facts=()):
    """根据源端事实生成一个函数的行为视图。"""
    return _Projector(function, list(ops), list(edges), list(regions), list(gaps), list(facts)).run()
