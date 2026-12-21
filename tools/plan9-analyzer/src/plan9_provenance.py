"""在单函数的结构化值 ID 上验证传递关系。所有合流分支都要有依据。"""

from collections import defaultdict

from plan9_isa import HIGH_BYTES, SEGMENT_REGISTERS, address_scale, effective_address, signed_imm32, unit

_MASK = 1 << 64
_ROOT, _FAIL = "root", "fail"


def _value(name):
    return isinstance(name, str) and name not in ("", "unknown") and not name.startswith("entry:")


def _symbol(name):
    """可作地址符号的值 ID。入口值只作同一符号的比较基准，不猜测其数值。"""
    return isinstance(name, str) and name not in ("", "unknown")


def _blocked(op):
    return op.get("gaps") or op.get("kind") in (None, "opaque", "call")


def _disp32(value):
    """折叠已编码的 32 位地址位移。"""
    return ((value + 0x80000000) & 0xFFFFFFFF) - 0x80000000


def _whole_copy(op):
    return (op["kind"] == "copy" and op.get("width") == 64 and op.get("write_width", 64) == 64
            and not op.get("extension") and not op.get("lane_effect"))


def merged_input(block, register):
    return block + ":in:" + register


def bound_address(op, arg):
    """核对段前缀规范化后的 SSA 绑定。旧 IR 若仍按原文变址或缺少输入，则无法证明同址。"""
    if arg.get("index") not in SEGMENT_REGISTERS and arg.get("base") not in SEGMENT_REGISTERS:
        return arg
    offset = arg.get("offset", 0)
    if (type(offset) is not int or not -(1 << 31) <= offset < (1 << 31) or offset != op.get("offset")
            or type(op.get("scale")) is not int or op["scale"] != 1
            or "scale" in arg and not address_scale(arg["scale"])):
        return None
    addr = effective_address(arg, lea=op.get("kind") == "address")
    for key in ("base", "index"):
        reg, value = addr.get(key), op.get(key)
        if reg is None:
            if value is not None:
                return None
            continue
        inputs = op.get("reads", {}).get(reg)
        if not inputs or not _symbol(value):
            return None
        if inputs != [value] and (len(inputs) == 1 or value != merged_input(op.get("block", ""), reg)
                                  or op.get("merged", {}).get(value) != inputs):
            return None
    return addr


def absolute_address(op):
    """基址值 ID 缺失也可能只是没有唯一到达定义。须由实际操作数核对纯 disp32。"""
    offset = op.get("offset")
    if (op.get("base") is not None or op.get("index") is not None
            or type(offset) is not int or not -(1 << 31) <= offset < (1 << 31)):
        return False
    args = [a for a in op.get("operands", ()) if a.get("kind") == "memory"]
    if len(args) != 1:
        return False
    arg = bound_address(op, args[0])
    return (arg is not None and not arg.keys() - {"kind", "offset", "raw"} and type(arg.get("offset", 0)) is int
            and arg.get("offset", 0) == offset)


def _offset(op):
    """只接受单一基址加常量。解引用、符号地址和参与运算的索引不等价于固定偏移。"""
    if op.get("write_width", op.get("width")) != 64 or op.get("memory") or op.get("accesses"):
        return None
    if op["kind"] == "address":
        if op.get("index") is not None:
            return None
        for arg in op.get("operands", ()):
            addr = bound_address(op, arg)
            if addr is None or addr.get("index") or addr.get("symbol"):
                return None
        if op.get("base") is None:
            return (None, op["offset"]) if absolute_address(op) else None
        if type(op.get("offset")) is int:
            return op["base"], _disp32(op["offset"])
    if op["kind"] in ("add", "sub") and op.get("width") == 64:
        # 指令级 IR 可能保留原始 uint32 位型。无操作码的代数表达式已给出完整位移。
        constant = op.get("constant")
        if op.get("opcode"):
            constant = signed_imm32(constant)
        if type(constant) is not int:
            return None
        return op.get("old"), constant if op["kind"] == "add" else -constant
    if op["kind"] in ("inc", "dec") and op.get("width") == 64:
        return op.get("old"), 1 if op["kind"] == "inc" else -1
    return None


def _indexed(op):
    """带变址的取址：结果 = 基址 + 变址×比例 + 位移。字段须完整，并与原始操作数一致。"""
    if (op["kind"] != "address" or op.get("write_width") != 64 or op.get("memory") or op.get("accesses")
            or not _symbol(op.get("base")) or not _symbol(op.get("index"))
            or not address_scale(op.get("scale"))
            or type(op.get("offset")) is not int):
        return None
    for arg in op.get("operands", ()):
        if arg.get("kind") == "memory" and (
                arg.get("symbol") or arg.get("shift") or bound_address(op, arg) is None):
            return None
    return op["base"], op["index"], op["scale"], _disp32(op["offset"])


def _address_step(op, name, index, scale, offset, ambiguous, block):
    """从 name 在本块内反向推一步。返回上一状态，_ROOT 表示 name 自身是根，_FAIL 表示定义有歧义。

    只穿过本块内的 64 位整宽复制、取址和 imm32 常量加减。定义在其他块、合流值、解引用、截断、
    扩展、带缺口或未建模的定义以及入口值都在此停住，name 自身作为根。
    """
    if op is None or name != op.get("result") or _blocked(op) or op.get("block") != block:
        return _ROOT
    if ambiguous:
        return _FAIL
    if _whole_copy(op) and not op.get("memory") and not op.get("accesses"):
        return (op["src"], index, scale, offset) if _symbol(op.get("src")) else _FAIL
    delta = _offset(op)
    if delta is not None:
        if op["kind"] != "address" and not _symbol(delta[0]):
            return _FAIL
        return delta[0], index, scale, (offset + delta[1]) % _MASK
    terms = _indexed(op)
    if terms is None:
        return _ROOT
    # 一个地址只容许一个变址分量；已累计变址再遇到带变址的取址时不能归约。
    return _FAIL if index is not None else (*terms[:3], (offset + terms[3]) % _MASK)


def _compose(form, index, scale, offset):
    """已归约形式加上 索引×比例 + 偏移。未知形式或两个变址分量不能合成。"""
    if form is None or form[1] is not None and index is not None:
        return None
    root, inner, factor, displacement = form
    return root, inner if inner is not None else index, factor if inner is not None else scale, (displacement + offset) % _MASK


class BlockAddresses:
    """按指令次序登记本块的地址。无法表示的结果以自身值 ID 为新根。"""

    def __init__(self):
        self.forms = {}

    def record(self, op):
        result = op.get("result")
        if not result or _blocked(op):
            return
        constant = op.get("constant_result")
        if op["kind"] == "copy" and not op.get("extension"):
            constant = op.get("constant")
        if type(constant) is int and constant == 0 and op["write_width"] in (32, 64):
            self.forms[result] = (None, None, None, 0)
            return
        step = _address_step(op, result, None, None, 0, False, op["block"])
        if isinstance(step, tuple) and (step[0] is None or _symbol(step[0])):
            if form := self.form(*step):
                self.forms[result] = form

    def form(self, base, index, scale, offset):
        """取址和实际访存共用基址、变址归约，比例为一时加数可交换。"""
        if index is not None:
            index, inner, _, bias = self.forms.get(index, (index, None, None, 0))
            if inner is not None:
                return None
            offset += bias * scale
        left = self.forms.get(base, (base, None, None, 0))
        merged = _compose(left, index, scale if index is not None else None, offset)
        if merged is None:
            return None
        root, index, scale, offset = merged
        if scale == 1 and (root is None or index < root):
            return index, root, 1 if root is not None else None, offset
        return merged


def uses_high_byte(op, register=None):
    """AH 等寄存器位于 8..15，不能将归并后的 AX 低字节视为原值。"""
    return any(a.get("register") in HIGH_BYTES and (register is None or unit(a["register"]) == register)
               for a in op.get("operands", ()))


def _transfer(op, mode, arg):
    """反向计算上一步仍需满足的条件。扩展必须发生一次，且保留原值的低位。"""
    if _whole_copy(op):
        return op.get("src"), mode, arg
    if mode == "address_offset":
        delta = _offset(op)
        if delta is not None:
            return delta[0], mode, arg - delta[1]
    width = op.get("width")
    out = op.get("write_width", width)
    if op.get("lane_effect") or width not in (8, 16, 32, 64) or out not in (8, 16, 32, 64):
        return None
    if uses_high_byte(op):
        return None
    if mode == "low_bits" and min(width, out) >= arg and op["kind"] == "and":
        mask = op.get("constant")
        if type(mask) is int and (mask + 1) % (1 << arg) == 0:
            return op.get("old"), mode, arg
    if op["kind"] != "copy":
        return None
    if mode == "low_bits" and min(width, out) >= arg:
        return op.get("src"), mode, arg
    ext = op.get("extension")
    if mode == "zero_extended" and (
        (not ext and width == out == 32) or (ext == "zero" and width < out and out in (32, 64))
    ):
        return op.get("src"), "identity", None
    if mode == "sign_extended" and ext == "sign" and width < out == 64:
        return op.get("src"), "identity", None
    return None


class Provenance:
    """按需索引同一函数，缓存查询结果。预算异常由调用方统一处理。"""

    def __init__(self, ops, charge, collect=False):
        self.ops = ops
        self.charge = charge
        self.definitions = None
        self.cache = {}
        self.forms = {}      # (值 ID, 块) → 地址的仿射形式；归约只在本块内进行
        self.collected = ({}, []) if collect else None

    def collect(self, op):
        """登记一个操作的定义和合流。与 _index 的扫描登记等价，只是省去第二次遍历。"""
        defined, merges = self.collected
        for name in (op.get("result"), op.get("loaded")):
            defined.setdefault(name, []).append(op)
        merges.extend(op.get("merged", {}).items())

    def _index(self):
        if self.definitions is not None:
            return
        definitions, merged = {}, {}
        invalid, ambiguous = set(), set()

        def define(name, op):
            if not _value(name):
                return
            if name in definitions:
                ambiguous.add(name)
            if name in definitions or _blocked(op):
                invalid.add(name)
            definitions[name] = op

        def merge(name, choices):
            self.charge()
            if not _value(name):
                return
            if not isinstance(choices, (list, tuple)) or not choices:
                invalid.add(name)
                return
            for parent in choices:
                self.charge()
                if not _value(parent):
                    invalid.add(name)
            choices = tuple(sorted({parent for parent in choices if _value(parent)}))
            if merged.setdefault(name, choices) != choices:
                invalid.add(name)

        if self.collected is None:
            for op in self.ops:
                self.charge()
                for name in (op.get("result"), op.get("loaded")):
                    define(name, op)
                for name, choices in op.get("merged", {}).items():
                    merge(name, choices)
        else:
            for name, found in self.collected[0].items():
                for op in found:
                    define(name, op)
            for name, choices in self.collected[1]:
                merge(name, choices)
        self.ambiguous = ambiguous | (definitions.keys() & merged.keys())
        self.invalid = invalid | self.ambiguous
        self.merged = merged
        self.definitions = definitions

    def leaves(self, value):
        """返回所有整值复制之前的定义值 ID。加载、常量和部分写入各自形成新值。"""
        if not _value(value):
            return "unknown", ()
        return self._walk(None, value, "leaves", None)

    def candidates(self, dst, mode, arg=None):
        """按源值建立候选索引，合流路径由 value_flow 再逐一验证。"""
        self._index()
        pending = [(dst, mode, arg)]
        seen = set()
        while pending:
            name, relation, need = pending.pop()
            if not _value(name) or name in seen or name in self.invalid:
                continue
            self.charge()
            seen.add(name)
            yield name
            if name in self.merged:
                for value in self.merged[name]:
                    self.charge()
                    pending.append((value, relation, need))
            else:
                op = self.definitions.get(name)
                if op and name == op.get("result"):
                    source = _transfer(op, relation, need)
                    if source is not None:
                        pending.append(source)

    def value_flow(self, src, dst, mode, arg=None):
        """证明从 src 到 dst 的指定关系，证据缺失时返回 unknown。"""
        if mode not in ("identity", "zero_extended", "sign_extended", "low_bits", "address_offset"):
            raise ValueError(f"unknown value flow mode: {mode}")
        if mode in ("low_bits", "address_offset"):
            if type(arg) is not int or (mode == "low_bits" and not 1 <= arg <= 64):
                raise ValueError(f"invalid argument for {mode}: {arg!r}")
        elif arg is not None:
            raise ValueError(f"unexpected argument for {mode}: {arg!r}")
        if not _value(src) or not _value(dst):
            return "unknown"
        return self._walk(src, dst, mode, arg)[0]

    def _walk(self, src, dst, mode, arg):
        self._index()
        root = (dst, mode, arg)
        key = (src, root)
        if key in self.cache:
            return self.cache[key]
        if src in self.invalid:
            return "unknown", ()
        # 反向遍历所有到达定义，再正向检查每个环都能从一个已知值进入。
        pending = [root]
        parents = defaultdict(list)
        seen, grounded, leaves = set(), set(), set()
        offsets = {}
        while pending:
            state = pending.pop()
            if state in seen:
                continue
            self.charge()
            seen.add(state)
            name, relation, need = state
            if not _value(name) or name in self.invalid:
                break
            cached = self.cache.get((src, state))
            if cached is not None:
                if cached[0] != "proven":
                    self.cache[key] = cached
                    return cached
                for leaf in cached[1]:
                    self.charge()
                    leaves.add(leaf)
                grounded.add(state)
                continue
            if name == src:
                if relation not in ("identity", "low_bits") and not (relation == "address_offset" and need == 0):
                    self.cache[key] = ("disproven", ())
                    return self.cache[key]
                grounded.add(state)
                continue
            if relation == "address_offset" and offsets.setdefault(name, need) != need:
                # 含非零地址递增的回边不能解释为固定偏移，禁止按偏移无限展开。
                break
            if name in self.merged:
                for incoming in self.merged[name]:
                    self.charge()
                    child = (incoming, relation, need)
                    parents[child].append(state)
                    pending.append(child)
                continue
            op = self.definitions.get(name)
            if op is None:
                break
            if relation == "leaves":
                if (not _whole_copy(op) or op.get("memory") or "constant" in op
                        or op.get("src") == op.get("loaded") and "loaded" in op):
                    leaves.add(name)
                    grounded.add(state)
                    continue
                child = (op.get("src"), relation, need)
            else:
                child = _transfer(op, relation, need) if name == op.get("result") else None
                if child is None:
                    self.cache[key] = ("disproven", ())
                    return self.cache[key]
            if not _value(child[0]):
                break
            parents[child].append(state)
            pending.append(child)
        else:
            pending = list(grounded)
            while pending:
                for parent in parents[pending.pop()]:
                    self.charge()
                    if parent not in grounded:
                        grounded.add(parent)
                        pending.append(parent)
            if len(grounded) == len(seen):
                answer = ("proven", tuple(sorted(leaves)))
                if len(leaves) <= 1:
                    for state in seen:
                        self.cache[src, state] = answer
                self.cache[key] = answer
                return answer
        self.cache[key] = ("unknown", ())
        return self.cache[key]

    def form(self, value, block):
        """地址值的仿射形式 (根值 ID, 索引值 ID 或 None, 比例或 None, 字节偏移)，不能归约时返回 None。

        归约只在本块内进行：沿本块的整宽复制、取址和 imm32 常量加减回溯，定义在其他块、
        合流值、截断或未知定义都在此停住，值自身作为根。结果按 (值, 块) 缓存并逐个扣费。
        """
        self._index()
        key = (value, block)
        if key in self.forms:
            return self.forms[key]
        result = self._walk_form(value, block) if _symbol(value) else None
        self.forms[key] = result
        return result

    def _walk_form(self, value, block):
        name, index, scale, offset = value, None, None, 0
        seen = set()
        while True:
            state = (name, index, scale, offset)
            if state in seen:
                return None
            seen.add(state)
            self.charge()
            cached = self.forms.get((name, block))
            if cached is not None:
                return _compose(cached, index, scale, offset)
            previous = _address_step(self.definitions.get(name), name, index, scale, offset,
                                     name in self.ambiguous, block)
            if previous == _ROOT:
                return state
            if previous != _FAIL and previous[0] is None:
                return previous
            if previous == _FAIL or not _symbol(previous[0]):
                return None
            name, index, scale, offset = previous
