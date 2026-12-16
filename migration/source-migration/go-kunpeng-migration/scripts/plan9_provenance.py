"""在单函数的结构化值 ID 上验证传递关系。所有合流分支都要有依据。"""

from collections import defaultdict


def _value(name):
    return isinstance(name, str) and name not in ("", "unknown") and not name.startswith("entry:")


def _blocked(op):
    return op.get("gaps") or op.get("kind") in (None, "opaque", "call")


def _whole_copy(op):
    return (op["kind"] == "copy" and op.get("width") == 64 and op.get("write_width", 64) == 64
            and not op.get("extension") and not op.get("lane_effect"))


def _offset(op):
    """只接受单一基址加常量。解引用、符号地址和参与运算的索引不等价于固定偏移。"""
    if op.get("write_width", op.get("width")) != 64 or op.get("memory") or op.get("accesses"):
        return None
    if op["kind"] == "address":
        if op.get("index") is not None or any(a.get("index") or a.get("symbol") for a in op.get("operands", ())):
            return None
        if type(op.get("offset")) is int:
            return op.get("base"), op["offset"]
    if op["kind"] in ("add", "sub") and op.get("width") == 64 and type(op.get("constant")) is int:
        return op.get("old"), op["constant"] if op["kind"] == "add" else -op["constant"]
    return None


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
    # AH 等寄存器位于 8..15，不能将其归并后的 AX 低字节视为原值。
    if any(a.get("register") in ("AH", "BH", "CH", "DH") for a in op.get("operands", ())):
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

    def __init__(self, ops, charge):
        self.ops = ops
        self.charge = charge
        self.definitions = None
        self.cache = {}

    def _index(self):
        if self.definitions is not None:
            return
        definitions, merged, invalid = {}, {}, set()
        for op in self.ops:
            self.charge()
            for name in (op.get("result"), op.get("loaded")):
                if not _value(name):
                    continue
                if name in definitions or _blocked(op):
                    invalid.add(name)
                definitions[name] = op
            for name, choices in op.get("merged", {}).items():
                self.charge()
                if not _value(name):
                    continue
                if not isinstance(choices, (list, tuple)) or not choices:
                    invalid.add(name)
                    continue
                incoming = set()
                for parent in choices:
                    self.charge()
                    if not _value(parent):
                        invalid.add(name)
                    else:
                        incoming.add(parent)
                choices = tuple(sorted(incoming))
                if merged.setdefault(name, choices) != choices:
                    invalid.add(name)
        self.invalid = invalid | (definitions.keys() & merged.keys())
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
