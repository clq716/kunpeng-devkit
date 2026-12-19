"""面向 Plan 9 属性图边集的值级数据流与控制流查询辅助类。"""

from collections import defaultdict


class ValueFlow:
    """将属性图中的定义-使用、控制依赖、循环携带与指令后继边建索引以支持常数时间查询。"""

    def __init__(self, graph):
        """遍历图边构建寄存器定义/使用表、控制依赖集、循环携带集与指令后继映射。"""
        # 多数读写只有一条边，查询时统一去重并返回不可变集合。
        self._defs = defaultdict(list)
        self._uses = defaultdict(list)
        self._control = set()
        self._carried = set()
        self._successors = defaultdict(dict)
        for edge in graph["edges"]:
            kind, src, dst = edge["kind"], edge["from"], edge["to"]
            if kind == "reaching_def":
                value = edge["value"]
                self._defs[dst, value].append(src)
                self._uses[src, value].append(dst)
            elif kind == "control_dependency":
                self._control.add((src, dst))
            elif kind == "loop_carried":
                self._carried.add((src, dst, edge["value"]))
            elif kind == "cfg_instruction":
                self._successors[src][dst] = edge.get("transfer", "next")

    def defs(self, instruction_id, value):
        """返回到达指定指令且写入目标值（寄存器/标志）的全部源节点 ID 集合。"""
        return frozenset(self._defs.get((instruction_id, value), ()))

    def uses(self, instruction_id, value):
        """返回消费指定指令所写目标值的全部指令节点 ID 集合。"""
        return frozenset(self._uses.get((instruction_id, value), ()))

    def control(self, branch_id, target_block_id):
        """判断目标基本块是否控制依赖于指定分支指令。"""
        return (branch_id, target_block_id) in self._control

    def carried(self, latch_id, header_id, value):
        """判断目标值是否沿回边 `(latch -> header)` 形成循环携带依赖。"""
        return (latch_id, header_id, value) in self._carried

    def successors(self, instruction_id):
        """返回指定指令在指令级控制流图中的直接后继映射 `{后继ID: 转移类型}`。"""
        return self._successors.get(instruction_id, {})
