"""Match registered compound atoms along a single-entry CPG path."""

from collections import defaultdict

import plan9_atoms as atoms
from plan9_atoms_sequences import SEQUENCES

FLAGS = frozenset({"CF", "OF", "SF", "ZF", "PF", "AF"})
BRANCH_FLAGS = {
    **dict.fromkeys(("JGT", "JG", "JNLE"), ("ZF", "SF", "OF")),
    **dict.fromkeys(("JCS", "JC", "JLO", "JB", "JNAE"), ("CF",)),
    **dict.fromkeys(("JLS", "JBE", "JNA"), ("CF", "ZF")),
}


def schedules(seq):
    """Enumerate valid orders of the rule roles once, before matching any project."""
    predecessors = [set() for _ in seq.steps]
    for a, b, _ in seq.links:
        predecessors[b].add(a)
    for a, b in seq.control_links:
        predecessors[b].add(a)

    def extend(path, remaining):
        if not remaining:
            yield path
        for role in sorted(remaining):
            if predecessors[role].isdisjoint(remaining):
                yield from extend((*path, role), remaining - {role})

    return extend((), set(range(len(seq.steps))))


STARTS = defaultdict(list)
for seq in SEQUENCES:
    for order in schedules(seq):
        for op in seq.steps[order[0]][0].split("|"):
            STARTS[op].append((seq, order))


def units(field, bindings, op):
    if field == "branch-flags":
        return BRANCH_FLAGS[op]
    if field in FLAGS:
        return (field,)
    value = bindings[field]
    return (value["reg"],) if "reg" in value else ("Z" + value["chunks"][0][1:],)


class CompoundFlow:
    def __init__(self, fn, blocks, incoming, flow):
        self.flow = flow
        self.nodes = {n["id"]: n for b in blocks.values() for n in b["instructions"]}
        self.block_ids = {
            n["id"]: fn["id"] + "/" + b["id"] for b in blocks.values() for n in b["instructions"]
        }
        self.labels = {b["instructions"][0]["id"]: b.get("labels", []) for b in blocks.values()}
        self.join_entries = {
            b["instructions"][0]["id"]
            for b in blocks.values()
            if len(incoming[b["id"]]) != 1 or b["id"] == fn.get("entry")
        }

    def branch(self, node):
        successors = self.flow.successors(node["id"])
        targets = {kind: target for target, kind in successors.items()}
        if (
            len(successors) != 2
            or set(targets) != {"taken", "fallthrough"}
            or not successors.keys() <= self.nodes.keys()
            or len(node["args"]) != 1
        ):
            return None
        taken = targets["taken"]
        if node["args"][0] not in self.labels.get(taken, ()):
            return None
        return targets

    def advance(self, node):
        src = node["id"]
        successors = self.flow.successors(src)
        if node.get("flow") == "taken":
            branch = self.branch(node)
            if not branch:
                return None
            dst = branch["fallthrough"]
            if not self.flow.control(src, self.block_ids[dst]):
                return None
        elif node.get("flow") in ("", "next") and len(successors) == 1:
            dst, kind = next(iter(successors.items()))
            if kind != "next":
                return None
        else:
            return None
        if dst in self.nodes and dst not in self.join_entries:
            return self.nodes[dst]
        return None

    def candidate_uses(self, seq, role, roles, values):
        """Intersect uses of the already bound producer roles before walking the CFG."""
        destinations = None
        aliases = seq.steps[role][0].split("|")
        for producer, consumer, field in seq.links:
            if consumer != role or producer not in roles:
                continue
            # All aliases in a comparison rule consume the same flags.
            for value in units(field, values, aliases[0]):
                uses = self.flow.uses(roles[producer]["id"], value)
                destinations = uses if destinations is None else destinations & uses
        if destinations is None:
            return None
        return {dst for dst in destinations if dst in self.nodes and self.nodes[dst]["op"] in aliases}

    def proof(self, seq, roles, values, skipped):
        ids = {node["id"] for node in roles}
        value_edges = []
        for producer, consumer, field in seq.links:
            src, dst = roles[producer], roles[consumer]
            for value in units(field, values, dst["op"]):
                if (
                    value not in src["writes"]
                    or value in src["undefined_flags"]
                    or value not in dst["reads"]
                    or self.flow.defs(dst["id"], value) != {src["id"]}
                ):
                    return None
                value_edges.append({"from": src["id"], "to": dst["id"], "value": value})
        control = []
        for n in roles:
            if n["op"].startswith("J"):
                edges = self.branch(n)
                if not edges:
                    return None
                control.append({"branch": n["id"], **edges})
        for branch, arm in seq.control_links:
            if not self.flow.control(roles[branch]["id"], self.block_ids[roles[arm]["id"]]):
                return None
        if "join_is_next_instruction" in seq.conditions.split() and self.flow.successors(roles[-1]["id"]) != {
            control[0]["taken"]: "next"
        }:
            return None
        if skipped:
            # No intervening instruction can change a selected input, consume an
            # intermediate, or overwrite an output. Its own effect still belongs
            # to the host; a single snippet cannot stand in for the whole span.
            reads = {v for n in roles for v in n["reads"]}
            writes = {v for n in roles for v in n["writes"]}
            if any(
                (reads | writes).intersection(n["writes"]) or writes.intersection(n["reads"]) for n in skipped
            ):
                return None
        external = []
        for n in roles:
            for v in n["writes"]:
                others = self.flow.uses(n["id"], v) - ids
                if others:
                    external.append({"from": n["id"], "value": v, "uses": sorted(others)})
        # A bare sequence expansion does not rebuild virtual x86 flags or
        # materialize the discarded V145 masks. Keep the witness for a larger
        # operator even when these outputs prevent separate lowering.
        discarded = {(n["id"], v) for n in roles for v in FLAGS}
        if seq.corpus == "V145":
            discarded.update(
                (roles[r]["id"], v)
                for r, field in enumerate(("r1", "r2", "r2", "mask"))
                for v in units(field, values, "")
            )
        live_discarded = [e for e in external if (e["from"], e["value"]) in discarded]
        return {
            "value_edges": value_edges,
            "branches": control,
            "external_uses": external,
            "interleaved": [n["id"] for n in skipped],
            "live_unpreserved": live_discarded,
            "standalone": not skipped and not live_discarded,
        }

    def match_rule(self, start, seq, order):
        roles, values, skipped = {}, {}, []
        node, seen = start, set()
        for i, role in enumerate(order):
            allowed = self.candidate_uses(seq, role, roles, values)
            if allowed is not None and not allowed:
                return None
            if i:
                node = self.advance(node)
            while node and node["id"] not in seen:
                seen.add(node["id"])
                if (
                    node.get("gaps") != []
                    or not isinstance(node.get("operands"), list)
                    or any(k not in node for k in ("reads", "writes", "memory", "undefined_flags"))
                ):
                    return None
                bound = atoms.bind_sequence_step(seq, role, node, values)
                if bound is not None and i and allowed is None:
                    # For parallel producers, the consumers of both bound values
                    # must intersect. An unrelated comparison can occur between them.
                    consumers = {dst for src, dst, _ in seq.links if src == role}
                    tentative = {**roles, role: node}
                    if any(not self.candidate_uses(seq, c, tentative, bound) for c in consumers):
                        bound = None
                if bound is not None and (allowed is None or node["id"] in allowed):
                    if node["op"].startswith("J") and not self.branch(node):
                        return None
                    roles[role], values = node, bound
                    break
                if not i or node.get("flow") not in ("", "next") or node["memory"]:
                    return None
                skipped.append(node)
                node = self.advance(node)
            else:
                return None
        canonical = [roles[i] for i in range(len(roles))]
        if atoms.sequence_args(seq, canonical) is None:
            return None
        proof = self.proof(seq, canonical, values, skipped)
        if proof is not None:
            return [roles[i] for i in order], canonical, [atoms.sequence_record(seq)], proof
        return None

    def matches(self, start):
        for seq, order in STARTS.get(start["op"], ()):
            if hit := self.match_rule(start, seq, order):
                yield hit
        # REP is a physical prefix and V153 is one physical encoding split
        # across data directives. Neither permits skipped bytes or another entry.
        if start["op"] not in {"REP", "REPN", "BYTE", "LONG"}:
            return
        path = [start]
        while len(path) < (2 if start["op"] in {"REP", "REPN"} else 5):
            node = self.advance(path[-1])
            if not node or node["id"] in {n["id"] for n in path}:
                break
            path.append(node)
            if start["op"] in {"BYTE", "LONG"} and any(
                n["op"] not in {"BYTE", "LONG"}
                or len(n["args"]) != 1
                or len(n.get("operands", [])) != 1
                or atoms.graph_arg("imm", n["args"][0], n["operands"][0]) is None
                for n in path
            ):
                break
            if forms := atoms.match_sequence(path):
                yield path, path, forms, {"standalone": True, "interleaved": [], "encoding_order": True}
