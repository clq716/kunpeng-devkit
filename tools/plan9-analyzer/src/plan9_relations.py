"""在单个函数的控制流与值 ID 上求证顺序、分支和字节范围关系。

沿前驱反向检查是否有绕过起点的路径。循环使用 CPG 已标出的自然循环与回边，
不会从块编号推断执行顺序。值 ID 不同只表示地址关系未知，不能证明内存独立。

访存地址先在本块内归约为 根值 + 索引×比例 + 字节偏移（见 plan9_provenance.Provenance.form），
关系判断和等址索引共用这一结果。区间按模 2^64 比较，地址回绕不改变结论。
"""

from bisect import bisect_right
from collections import defaultdict

from plan9_calls import memory_barrier
from plan9_gc_safety import fp_address, offset as address_offset
from plan9_isa import GPRS, VECTOR_SEGMENTS as SEGMENT_BITS, VECTOR_UNITS, VECTOR_WIDTHS, address_scale, preserves_vector_low, unit
from plan9_provenance import Provenance, _MASK, _compose, _symbol, absolute_address, bound_address, uses_high_byte


ORDER_SCOPES = ("adjacent", "block", "function", "iteration", "carried")


def _verdict(condition):
    return "proven" if condition else "disproven"


def _possible_write(op):
    """与建图共用同一组已证效果：仅公式未知或输入未知的纯读操作不阻断内存稳定性。"""
    if op["kind"] in ("opaque", "call") or memory_barrier(op):
        return True
    if op.get("memory") not in (None, "read", "prefetch"):
        return True
    return any(access.get("access") not in ("read", "prefetch") for access in op.get("accesses", ()))


def access_width(op, *, explicit=False):
    """单次连续访存的实际位宽。多地址、带掩码或离散访存不能按一个连续范围解释。"""
    if op.get("memory") not in ("read", "write", "read-write"):
        return None
    accesses = op.get("accesses", ())
    if len(accesses) > 1:
        return None
    access = accesses[0] if accesses else {}
    if any(k in access for k in ("mask", "lanes", "index_bits")) or access.get("access", op["memory"]) != op["memory"]:
        return None
    width = access.get("width_bits", None if explicit else op.get("width"))
    return width if type(width) is int and width > 0 and width % 8 == 0 else None


# 名字到物理单元、实际读取段数的映射只取决于架构表。
_VECTOR_READS = {name: (unit(name), SEGMENT_BITS.index(bits) + 1) for name, bits in VECTOR_WIDTHS.items()}


def vector_read_segments(op):
    """返回操作数与隐式读取可能读到的位段 {单元: 位段数}。

    只按操作数角色、真实位宽和隐式读写计算。传统 SSE 写入目的寄存器时对旧值的依赖是保留，
    不是读取，不计入。没有对应操作数的隐式读取没有逐位使用范围，按整个物理寄存器读取。
    """
    reads = {}
    for operand, role in zip(op["operands"], op["roles"]):
        for key in ("register", "index"):
            name = operand.get(key)
            if name in _VECTOR_READS and (key == "index" and role != "ignore" or key == "register"
                                          and role in ("read", "read-write", "target", "unknown")):
                reg, count = _VECTOR_READS[name]
                reads[reg] = max(reads.get(reg, 0), count)
    for name in op["reads"]:
        if name in VECTOR_UNITS and name not in reads and name not in op["writes"]:
            reads[name] = len(SEGMENT_BITS)
    return reads


def vector_write_segments(op):
    """op 写入的每个向量单元的三个位段状态。written 的整段都是本操作的数据结果，preserve 保留旧值，
    zero 由 VEX/EVEX 编码或不足 128 位的写入清零，unknown 无法精确表示（掩码合并、部分写、结构或编码不明）。
    """
    units = VECTOR_UNITS.intersection(op["writes"])
    if not units:
        return {}
    if preserves_vector_low(op):
        return dict.fromkeys(units, ("preserve",) + ("zero",) * (len(SEGMENT_BITS) - 1))
    lane = op.get("lane_effect") or {}
    if op["gaps"] or (lane.get("mask") or {}).get("inactive") == "merge":
        return dict.fromkeys(units, ("unknown",) * len(SEGMENT_BITS))
    # Plan 9 的 V 前缀助记符只有 VEX/EVEX 编码；通道效果里的编码字段是同一结论的另一种证据。
    encoded = op["opcode"].startswith("V") or bool(
        lane.get("encoding") or lane.get("zero_upper") or lane.get("above_xmm") == "zero")
    above = "zero" if encoded else "preserve"
    if op["write_width"] >= SEGMENT_BITS[0]:
        # 128 的整数倍写入覆盖整段，只有没写到的位段才谈清零或保留。
        full = sum(upper <= op["write_width"] for upper in SEGMENT_BITS)
        return dict.fromkeys(units, ("written",) * full + (above,) * (len(SEGMENT_BITS) - full))
    if lane.get("xmm_upper") == "preserve":
        low = "preserve"
    elif lane.get("xmm_upper") in ("zero", "copy") or lane.get("zero_upper"):
        low = "zero"
    else:
        low = "preserve" if not encoded else "unknown"
    return dict.fromkeys(units, (low, above, above))


def vector_transfer(op):
    """仅在一次等宽的向量传送中，寄存器值才与整个访存值相同。"""
    if (op["kind"] != "move" or op.get("gaps") or op.get("lane_effect", {}).get("mask")
            or len(op.get("accesses", ())) != 1 or op.get("roles") != ["read", "write"]):
        return False
    width = access_width(op, explicit=True)
    operands = op.get("operands", ())
    if not width or width != op.get("width") or width != op.get("write_width") or len(operands) != 2:
        return False
    index = 0 if op.get("memory") == "read" else 1
    return (op.get("memory") in ("read", "write") and op["accesses"][0].get("operand") == index
            and operands[index]["kind"] == "memory"
            and VECTOR_WIDTHS.get(operands[1 - index].get("register")) == width)


def memory_events(op):
    """读改写的两个事件共用操作 ID。只保留已证明的写入值，算术结果不能充当读出的值。"""
    width = access_width(op)
    if width is None:
        return []
    fields = {key: op[key] for key in ("base", "index", "offset", "scale") if key in op}
    fields.update(operation=op["id"], width=width)
    # 寄存器 ID 只定位整个单元，不能据此证明高低字节之间的传值。
    high_byte = width == 8 and uses_high_byte(op)
    events = []
    if op["memory"] in ("read", "read-write"):
        read = dict(fields, id=op["id"] + ":read", memory="read")
        if "loaded" in op:
            read["loaded"] = op["loaded"]
        if not high_byte:
            if "result" in op and (op["kind"] == "copy" or vector_transfer(op)):
                read["result"] = op["result"]
            elif "loaded" in op:
                read["result"] = op["loaded"]
        events.append(read)
    if op["memory"] in ("write", "read-write"):
        write = dict(fields, id=op["id"] + ":write", memory="write")
        if not high_byte and "store" in op and (op["memory"] == "write" or op["kind"] == "atomic-exchange"):
            write["store"] = op["store"]
        events.append(write)
    return events


def _interval(op):
    """提取非符号寻址的连续访存。返回原始的基址、变址、比例、位移和实际访问字节数。"""
    width = access_width(op)
    if width is None or op["kind"] in ("opaque", "call"):
        return None
    base, index = op.get("base"), op.get("index")
    offset, scale = op.get("offset"), op.get("scale")
    if not _symbol(base) and not absolute_address(op):
        return None
    if index is not None and (not _symbol(index) or not address_scale(scale)):
        return None
    if type(offset) is not int:
        return None
    for arg in op.get("operands", ()):
        if arg.get("kind") != "memory":
            continue
        addr = bound_address(op, arg)
        if addr is None or addr.get("symbol") or addr.get("index") and not index:
            return None
    return base, index, scale if index else None, offset, width // 8


def _leaf_interval(op):
    """写点以被调方入口寄存器为基址，不能从合并后的依赖寄存器列表猜测地址。"""
    effect = op.get("call_effect") or {}
    write = effect.get("write_dependencies") or {}
    store = write.get("store")
    if (not isinstance(store, dict) or not effect.get("callee") or effect.get("via")
            or effect.get("memory_accesses") != ["write"] or write.get("memory") is not False
            or write.get("unresolved") is not False or write.get("flags") or write.get("conditions")):
        return
    base, offset, width = store.get("base"), store.get("offset"), store.get("width_bits")
    if (not isinstance(base, str) or base not in GPRS or base not in write.get("registers", ())
            or base not in effect.get("inputs", ()) or base in op["writes"]
            or type(offset) is not int or not -(1 << 31) <= offset < (1 << 31)
            or type(width) is not int or width not in (8, 16, 32, 64)):
        return
    defs = op["reads"].get(base, ())
    if isinstance(defs, (list, tuple)) and len(defs) == 1 and _symbol(defs[0]):
        return defs[0], None, None, offset, width // 8


def _interval_bytes(raw, addresses):
    if raw is None:
        return ()
    form = addresses.form(*raw[:4]) or raw[:4]
    anchor, start = form[:3], form[3]
    return tuple((anchor, (start + i) % _MASK) for i in range(raw[4]))


def access_bytes(op, addresses, *, stack_delta=None):
    """仅传播未知值时，按单次连续访问、已证压栈或直接叶写生成字节键。"""
    if op["kind"] == "call":
        return _interval_bytes(_leaf_interval(op), addresses)
    width = access_width(op, explicit=True)
    if width is None or width > SEGMENT_BITS[-1] or op["kind"] == "opaque":
        return ()
    operand = op["accesses"][0].get("operand")
    args = op.get("operands", ())
    if op["kind"] == "push":
        # 仅接受单个隐式写。含内存源的压栈有两次访问，不能把读地址当写地址。
        if (type(stack_delta) is not int or stack_delta != -(width // 8) or op.get("offset") != stack_delta
                or operand is not None or op["memory"] != "write" or op.get("width") != width
                or op.get("index") is not None or op["reads"].get("SP") != [op.get("base")]
                or len(args) != 1 or args[0].get("kind") not in ("register", "immediate")):
            return ()
        arg = None
    elif type(operand) is int and 0 <= operand < len(args) and args[operand].get("kind") == "memory":
        arg = args[operand]
    else:
        return ()
    if arg and fp_address(arg):
        # FP 槽由相对偏移定位，与参数显示名无关。不能和物理 SP 或其他基址混用。
        start = address_offset(arg)
        if type(start) is not int or arg["symbol"].get("offset", start) != start:
            return ()
        return tuple(("FP", (start + i) % _MASK) for i in range(width // 8))
    return _interval_bytes(_interval(op), addresses)


class Relations:
    """整数下标均指向同一份操作序列。charge 的异常直接交给调用者处理。"""

    def __init__(self, ops, function, charge, provenance=None):
        self.ops, self.charge = ops, charge
        self.last = {}
        self.writes = defaultdict(list)
        self.raw = []
        for pos, op in enumerate(ops):
            charge()
            block = op["block"]
            self.last[block] = pos
            if _possible_write(op):
                self.writes[block].append(pos)
            self.raw.append(None if op.get("gaps") else _interval(op))
        self.reduced = [False] * len(self.raw)
        self.origin = provenance

        self.entry = (function or {}).get("entry")
        self.pred = defaultdict(list)
        self.succ = defaultdict(list)
        self.membership = defaultdict(set)
        self.loops = {}
        self.back = set()
        self.paths = {}
        self.complete = self.entry in self.last
        self.structured = False
        if self.complete:
            self._graph(function)

    def provenance(self):
        if self.origin is None:
            self.origin = Provenance(self.ops, self.charge)
        return self.origin

    def range(self, pos):
        """访存 pos 的半开字节区间 ((根, 索引, 比例), 起, 止)，相对 根 + 索引×比例，按模 2^64。

        基址与变址在本块内分别归约，变址的常量位移乘以访问比例；长度取实际访问位宽。
        两次访问的根、索引和比例相同才可以比较。访问形态未知（掩码、多地址、符号寻址等）时为 None。
        """
        if self.reduced[pos] is False:
            self.reduced[pos] = None if self.raw[pos] is None else self._reduce(pos)
        return self.reduced[pos]

    def _reduce(self, pos):
        # 归约只在本块内进行；新增的工作是 form 走过的每个定义，由 form 逐个扣费。
        base, index, scale, offset, size = self.raw[pos]
        block = self.ops[pos]["block"]
        form = self.provenance().form(base, block)
        if form is not None:
            if index is None:
                reduced = _compose(form, None, None, offset)
            else:
                # 变址的常量位移乘以访问比例；变址值自身带变址分量时两个分量不能合并。
                inner = self.provenance().form(index, block)
                reduced = _compose(form, inner[0], scale, offset + inner[3] * scale) if inner and inner[1] is None else None
            if reduced is not None:
                return reduced[:3], reduced[3], reduced[3] + size
        # 不能归约的访问以原始寻址字段作符号，未改写的地址保留原有可证的关系。
        # 终点不取模：跨回绕点的区间由 memory_relation 旋转后比较，equal 与 disjoint 不得同时成立。
        start = offset % _MASK
        return (base, index, scale), start, start + size

    def _graph(self, function):
        for edge in function.get("edges", ()):
            self.charge()
            src, dst = edge["from"], edge.get("to")
            kind = edge["kind"]
            if src not in self.last or kind in ("return", "trap"):
                continue
            if kind == "call" and not dst:
                # 外部调用的控制流沿 next 继续。调用本身是内存障碍。
                continue
            if dst not in self.last or edge.get("unresolved_reason") or kind in ("unresolved", "call"):
                self.complete = False
                return
            self.pred[dst].append((src, kind))
            self.succ[src].append((dst, kind))
        for region in function.get("regions", ()):
            self.charge()
            if region.get("kind") != "loop":
                continue
            header = region["header"]
            members, tails = set(), []
            for block in region["blocks"]:
                self.charge()
                members.add(block)
                self.membership[block].add(header)
            for edge in region.get("back_edges", ()):
                self.charge()
                if edge["to"] != header or edge["from"] not in members:
                    return
                tails.append(edge["from"])
                self.back.add((edge["from"], header))
            if not tails or header not in members:
                return
            self.loops[header] = (members, tails)
        # 去掉已知回边后仍有环，或有块不能从入口到达时，不推断跨块迭代关系。
        pending, seen, remaining_back = [self.entry], set(), self.back.copy()
        degree = dict.fromkeys(self.last, 0)
        while pending:
            src = pending.pop()
            if src in seen:
                continue
            seen.add(src)
            for dst, _ in self.succ[src]:
                self.charge()
                pending.append(dst)
                if (src, dst) in self.back:
                    remaining_back.discard((src, dst))
                else:
                    degree[dst] += 1
        if len(seen) != len(self.last):
            self.complete = False
            return
        if remaining_back:
            return
        queue = [node for node in degree if not degree[node]]
        while queue:
            src = queue.pop()
            self.charge()
            for dst, _ in self.succ[src]:
                self.charge()
                if (src, dst) not in self.back:
                    degree[dst] -= 1
                    if not degree[dst]:
                        queue.append(dst)
        self.structured = not any(degree.values())

    def _paths(self, start, end):
        """缓存从 end 反向至 start 的中间块、离开 start 的边类型及是否经过回边。"""
        self.charge()
        key = start, end
        if key in self.paths:
            return self.paths[key]
        pending, visited = [end], {end: None}
        via, crossed = set(), False
        while pending:
            dst = pending.pop()
            if dst == self.entry:
                self.paths[key] = ("disproven", (), (), False)
                return self.paths[key]
            for src, kind in self.pred[dst]:
                self.charge()
                crossed |= (src, dst) in self.back
                if src == start:
                    via.add(kind)
                elif src not in visited:
                    visited[src] = None
                    pending.append(src)
        del visited[end]
        self.paths[key] = (_verdict(bool(via)), tuple(visited), via, crossed)
        return self.paths[key]

    def _carried(self, a, b):
        """证明从本轮 a 跨一条回边到下一轮 b。每条可能的回边都必须经过 a。"""
        x, y = self.ops[a]["block"], self.ops[b]["block"]
        if not self.structured:
            return "unknown"
        headers = self.membership[x]
        if not headers or headers != self.membership[y]:
            return "disproven"
        header = min(headers, key=lambda h: (len(self.loops[h][0]), h))
        members, tails = self.loops[header]
        if x == y:
            if a < b:
                return "disproven"
        else:
            # 若从 a 不经过回边也可能到 b，不能声称它们位于相邻两轮。
            pending, seen = [x], {x}
            while pending:
                src = pending.pop()
                for dst, _ in self.succ[src]:
                    self.charge()
                    if dst not in members or (src, dst) in self.back or dst in seen:
                        continue
                    if dst == y:
                        return "disproven"
                    seen.add(dst)
                    pending.append(dst)
        for start, end in [(header, y)] + [(x, tail) for tail in tails]:
            self.charge()
            if start != end:
                verdict, _, _, crossed = self._paths(start, end)
                if verdict != "proven" or crossed:
                    return "unknown"
        return "proven"

    def precedes(self, a, b, scope):
        """function 要求严格支配。iteration 还要求在同一层循环中且无需越过回边。"""
        self.charge()
        if scope not in ORDER_SCOPES:
            raise ValueError(f"unknown order scope {scope!r}")
        x, y = self.ops[a]["block"], self.ops[b]["block"]
        if scope == "adjacent":
            # 连续的操作序号只在同一基本块内有意义，不按行号或块排列推断。
            return _verdict(x == y and b == a + 1)
        if scope == "carried":
            return self._carried(a, b) if self.complete else "unknown"
        if x == y:
            return _verdict(a < b)
        if scope == "block":
            return "disproven"
        if not self.complete:
            return "unknown"
        verdict, _, _, crossed = self._paths(x, y)
        if scope == "function" or verdict != "proven":
            return verdict
        if not self.structured or crossed:
            return "unknown"
        return _verdict(self.membership[x] == self.membership[y])

    def guarded_by(self, event, branch, outcome):
        """要求指定边支配事件。两条分支都能到达的汇合点不受任何一侧单独保护。"""
        self.charge()
        if outcome not in ("taken", "fallthrough"):
            raise ValueError(f"unknown branch outcome {outcome!r}")
        op = self.ops[branch]
        x, y = op["block"], self.ops[event]["block"]
        if not self.complete or op.get("gaps"):
            return "unknown"
        if op["kind"] != "branch" or self.last[x] != branch or x == y:
            return "disproven"
        if sorted(kind for _, kind in self.succ[x]) != ["fallthrough", "taken"]:
            return "unknown"
        verdict, _, via, _ = self._paths(x, y)
        return _verdict(verdict == "proven" and via == {outcome})

    def guard_candidates(self, event, outcome):
        """反向索引能到达事件的分支，候选边的支配性须另行验证。"""
        if not self.complete:
            return
        block = self.ops[event]["block"]
        pending, seen, yielded = [block], {block}, set()
        while pending:
            for src, kind in self.pred[pending.pop()]:
                self.charge()
                if src not in seen:
                    seen.add(src)
                    pending.append(src)
                if kind == outcome and src not in yielded:
                    yielded.add(src)
                    yield self.ops[self.last[src]]["id"]

    def memory_relation(self, a, b, expect):
        """比较同一符号地址上的半开字节区间。contains 表示 a 完整包含 b，包含相等情形。

        终点允许越过 2^64，两个区间先旋转到同一原点再比较：跨回绕点的区间与相邻、
        包含和相交按同一套半开区间规则判定，equal 与 disjoint 不得同时成立。
        根、索引或比例不同只得到 unknown，不能证明相离。
        """
        self.charge()
        if expect not in ("equal", "contains", "overlap", "disjoint"):
            raise ValueError(f"unknown memory relation {expect!r}")
        left, right = self.range(a), self.range(b)
        if not left or not right or left[0] != right[0]:
            return "unknown"
        (_, lo, hi), (_, start, stop) = left, right
        width, size, delta = hi - lo, stop - start, (start - lo) % _MASK
        if expect == "equal":
            return _verdict(delta == 0 and width == size)
        if expect == "contains":
            # 旋转后 a 恒为 [0, width)；回绕的 b 头段落在 a 之外，包含仍只有单条件。
            return _verdict(delta + size <= width)
        overlap = delta < width or delta + size > _MASK
        return _verdict(overlap if expect == "overlap" else not overlap)

    def memory_stable(self, a, b):
        """检查同轮从 a 到 b 的所有路径。读改写的写事件发生在起点读事件之后。"""
        ordered = self.precedes(a, b, "iteration")
        if ordered != "proven":
            return ordered
        if not self.range(a):
            return "unknown"
        if self.ops[a].get("memory") == "read-write":
            return "disproven"
        x, y = self.ops[a]["block"], self.ops[b]["block"]
        blocks = (x,) if x == y else (x, *self._paths(x, y)[1], y)
        verdict = "proven"
        for block in blocks:
            self.charge()
            writes = self.writes[block]
            first = bisect_right(writes, a) if block == x else 0
            for idx in range(first, len(writes)):
                pos = writes[idx]
                if block == y and pos >= b:
                    break
                overlap = self.memory_relation(a, pos, "overlap")
                if overlap == "proven":
                    return "disproven"
                # 已知地址不相交也不能跨过屏障证明值不变。同址写入仍优先判定为覆盖。
                if overlap == "unknown" or memory_barrier(self.ops[pos]):
                    verdict = "unknown"
        return verdict
