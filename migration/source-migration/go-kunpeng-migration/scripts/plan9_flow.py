"""Value-specific queries over the edges of an extracted Plan 9 property graph."""

from collections import defaultdict


class UnknownShape(ValueError):
    pass


def require(ok):
    if not ok:
        raise UnknownShape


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

    def transfers(self, fn, blocks):
        """Return closed block transfers when both CPG views prove the same paths."""
        entries = {}
        for block in blocks:
            code = block["instructions"]
            if not code or any(ins["gaps"] for ins in code):
                return None
            entries[block["id"]] = code[0]["id"]
            for pos in range(1, len(code)):
                if self.successors(code[pos - 1]["id"]) != {code[pos]["id"]: "next"}:
                    return None

        outgoing = {key: {} for key in entries}
        for edge in fn["edges"]:
            src, kind, dst = edge["from"], edge["kind"], edge.get("to") or None
            if src not in entries:
                continue
            if edge.get("unresolved_reason") or kind in outgoing[src]:
                return None
            if (kind == "return" and dst is not None) or (kind != "return" and dst not in entries):
                return None
            outgoing[src][kind] = dst

        for block in blocks:
            end = block["instructions"][-1]["id"]
            dest = outgoing[block["id"]]
            if dest.keys() not in ({"return"}, {"jump"}, {"next"}, {"taken", "fallthrough"}):
                return None
            if self.successors(end) != {entries[dst]: kind for kind, dst in dest.items() if dst is not None}:
                return None
            if "taken" in dest and (
                dest["taken"] == dest["fallthrough"]
                or not any(self.control(end, fn["id"] + "/" + dst) for dst in dest.values())
            ):
                return None
        return outgoing


def guarded_regions(fn, blocks, flow):
    """Yield closed return-bearing arms that initialize their own ABI inputs and contain a loop."""
    loops = [r for r in fn["regions"] if r["kind"] == "loop"]
    if not loops:
        return
    nodes = {b["id"]: b for b in blocks}
    outgoing, incoming = defaultdict(list), defaultdict(set)
    for e in fn["edges"]:
        outgoing[e["from"]].append(e)
        if e.get("to"):
            incoming[e["to"]].add(e["from"])
        # An indirect jump elsewhere in this TEXT can enter an interior label.
        if e["from"] in nodes and e["kind"] != "call" and e.get("unresolved_reason"):
            return
    # Exclude terminal arms and other non-loop work before computing the
    # forward closure of any candidate. This sweep is shared by all guards.
    upstream = set()
    pending = [r["header"] for r in loops]
    while pending:
        b = pending.pop()
        if b in nodes and b not in upstream:
            upstream.add(b)
            pending.extend(incoming[b])

    for root in sorted(upstream):
        if root == fn["entry"] or len(incoming[root]) != 1:
            continue
        prologue = nodes[root]["instructions"]
        if not any(
            a.get("kind") == "memory"
            and a.get("symbol", {}).get("pseudo") == "FP"
            and i["op"].startswith("MOV")
            and i["memory"]
            and i["memory"][0]["access"] == "read"
            for i in prologue
            for a in i["operands"][:1]
        ):
            continue
        parent = next(iter(incoming[root]))
        if parent not in nodes:
            continue
        branches = outgoing[parent]
        arms = {e["kind"]: e.get("to") for e in branches}
        if (
            len(branches) != 2
            or arms.keys() != {"taken", "fallthrough"}
            or len(set(arms.values())) != 2
            or not nodes.keys() >= set(arms.values())
            or any(e.get("unresolved_reason") for e in branches)
        ):
            continue
        end = nodes[parent]["instructions"][-1]
        successors = {nodes[t]["instructions"][0]["id"]: kind for kind, t in arms.items()}
        target = end.get("operands", [])
        if (
            end["gaps"]
            or end["flow"] != "taken"
            or len(target) != 1
            or target[0].get("kind") != "symbol"
            or target[0].get("symbol", {}).get("name") not in nodes[arms["taken"]]["labels"]
            or flow.successors(end["id"]) != successors
            or not flow.control(end["id"], fn["id"] + "/" + root)
        ):
            continue
        members, todo = set(), [root]
        while todo:
            b = todo.pop()
            if b in members:
                continue
            if b == parent or b == fn["entry"] or b not in nodes:
                break
            members.add(b)
            todo.extend(e["to"] for e in outgoing[b] if e.get("to"))
        else:
            # No join may admit another path, even one that jumps directly
            # into the loop body or shares only the final write/RET.
            if any(incoming[b] - members for b in members if b != root):
                continue
            regions = [r for r in loops if r["header"] in members and members.issuperset(r["blocks"])]
            sub_blocks = [b for b in blocks if b["id"] in members]
            edges = [e for b in sub_blocks for e in outgoing[b["id"]]]
            if not regions or not any(e["kind"] == "return" for e in edges):
                continue
            sub_fn = {
                **fn,
                "entry": root,
                "blocks": sub_blocks,
                "edges": edges,
                "reachable_blocks": [b["id"] for b in sub_blocks],
                "regions": regions,
            }
            if flow.transfers(sub_fn, sub_blocks) is None:
                continue
            kind = next(k for k, t in arms.items() if t == root)
            fallback = next(t for t in arms.values() if t != root)
            yield (
                sub_fn,
                sub_blocks,
                {
                    "branch": end["id"],
                    "guard_block": parent,
                    "entry": root,
                    "transfer": kind,
                    "fallback": fallback,
                },
            )
