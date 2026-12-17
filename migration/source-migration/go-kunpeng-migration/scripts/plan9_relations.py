"""在单个函数的控制流与值 ID 上求证顺序、分支和字节范围关系。

沿前驱反向检查是否有绕过起点的路径。循环使用 CPG 已标出的自然循环与回边，
不会从块编号推断执行顺序。值 ID 不同只表示地址关系未知，不能证明内存独立。
"""

from bisect import bisect_right
from collections import defaultdict

from plan9_calls import memory_barrier


def _verdict(condition):
    return "proven" if condition else "disproven"


def _possible_write(op):
    """与建图共用同一组已证效果：仅公式未知或输入未知的纯读操作不阻断内存稳定性。"""
    if op["kind"] in ("opaque", "call") or memory_barrier(op):
        return True
    if op.get("memory") not in (None, "read", "prefetch"):
        return True
    return any(access.get("access") not in ("read", "prefetch") for access in op.get("accesses", ()))


def _access_width(op):
    """单次连续访存的实际位宽。多地址、带掩码或离散访存不能按一个连续范围解释。"""
    if op.get("memory") not in ("read", "write", "read-write"):
        return None
    accesses = op.get("accesses", ())
    if len(accesses) > 1:
        return None
    access = accesses[0] if accesses else {}
    if any(k in access for k in ("mask", "lanes", "index_bits")) or access.get("access", op["memory"]) != op["memory"]:
        return None
    width = access.get("width_bits", op.get("width"))
    return width if type(width) is int and width > 0 and width % 8 == 0 else None


def memory_events(op):
    """读改写的两个事件共用操作 ID。只保留已证明的写入值，算术结果不能充当读出的值。"""
    width = _access_width(op)
    if width is None:
        return []
    fields = {key: op[key] for key in ("base", "index", "offset", "scale") if key in op}
    fields.update(operation=op["id"], width=width)
    events = []
    if op["memory"] in ("read", "read-write"):
        read = dict(fields, id=op["id"] + ":read", memory="read")
        if "loaded" in op:
            read["loaded"] = read["result"] = op["loaded"]
        if op["kind"] == "copy" and "result" in op:
            read["result"] = op["result"]
        events.append(read)
    if op["memory"] in ("write", "read-write"):
        write = dict(fields, id=op["id"] + ":write", memory="write")
        if op["memory"] == "write" and "store" in op:
            write["store"] = op["store"]
        events.append(write)
    return events


def _interval(op):
    """只接收无缺口、非符号寻址的连续访存。"""
    width = _access_width(op)
    if width is None or op.get("gaps") or op["kind"] in ("opaque", "call"):
        return None
    base, index = op.get("base"), op.get("index")
    offset, scale = op.get("offset"), op.get("scale")
    if not isinstance(base, str) or base in ("", "unknown"):
        return None
    if index is not None and (not isinstance(index, str) or index in ("", "unknown")
                              or type(scale) is not int or scale not in (1, 2, 4, 8)):
        return None
    if type(offset) is not int:
        return None
    for arg in op.get("operands", ()):
        if arg.get("kind") == "memory" and (arg.get("symbol") or (arg.get("index") and not index)):
            return None
    return (base, index, scale if index else None), offset, offset + width // 8


class Relations:
    """整数下标均指向同一份操作序列。charge 的异常直接交给调用者处理。"""

    def __init__(self, ops, function, charge):
        self.ops, self.charge = ops, charge
        self.last = {}
        self.writes = defaultdict(list)
        self.ranges = []
        for pos, op in enumerate(ops):
            charge()
            block = op["block"]
            self.last[block] = pos
            if _possible_write(op):
                self.writes[block].append(pos)
            self.ranges.append(_interval(op))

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
        if scope not in ("block", "function", "iteration", "carried"):
            raise ValueError(f"unknown order scope {scope!r}")
        x, y = self.ops[a]["block"], self.ops[b]["block"]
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
        """比较符号地址的半开字节区间。contains 表示 a 完整包含 b，包含相等情形。"""
        self.charge()
        if expect not in ("equal", "contains", "overlap", "disjoint"):
            raise ValueError(f"unknown memory relation {expect!r}")
        left, right = self.ranges[a], self.ranges[b]
        if not left or not right or left[0] != right[0]:
            return "unknown"
        (_, lo, hi), (_, start, stop) = left, right
        if expect == "equal":
            return _verdict(lo == start and hi == stop)
        if expect == "contains":
            return _verdict(lo <= start and hi >= stop)
        overlap = lo < stop and start < hi
        return _verdict(overlap if expect == "overlap" else not overlap)

    def memory_stable(self, a, b):
        """检查同轮从 a 到 b 的所有路径。读改写的写事件发生在起点读事件之后。"""
        ordered = self.precedes(a, b, "iteration")
        if ordered != "proven":
            return ordered
        if not self.ranges[a]:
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
                if overlap == "unknown":
                    verdict = "unknown"
        return verdict
