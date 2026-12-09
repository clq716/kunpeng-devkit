"""Value-specific queries over the edges of an extracted Plan 9 property graph."""

from collections import defaultdict


class ValueFlow:
    def __init__(self, graph):
        self._defs = defaultdict(set)
        self._uses = defaultdict(set)
        self._control = set()
        self._carried = set()
        self._successors = defaultdict(dict)
        for edge in graph["edges"]:
            kind, src, dst = edge["kind"], edge["from"], edge["to"]
            if kind == "reaching_def":
                value = edge["value"]
                self._defs[dst, value].add(src)
                self._uses[src, value].add(dst)
            elif kind == "control_dependency":
                self._control.add((src, dst))
            elif kind == "loop_carried":
                self._carried.add((src, dst, edge["value"]))
            elif kind == "cfg_instruction":
                self._successors[src][dst] = edge.get("transfer", "next")

    def defs(self, instruction_id, value):
        return frozenset(self._defs.get((instruction_id, value), ()))

    def uses(self, instruction_id, value):
        return frozenset(self._uses.get((instruction_id, value), ()))

    def control(self, branch_id, target_block_id):
        return (branch_id, target_block_id) in self._control

    def carried(self, latch_id, header_id, value):
        return (latch_id, header_id, value) in self._carried

    def successors(self, instruction_id):
        return self._successors.get(instruction_id, {})
