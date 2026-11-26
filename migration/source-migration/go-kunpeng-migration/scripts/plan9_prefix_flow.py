"""Prove bounded prefix length for two byte streams on paths through a CPG loop."""

import re
from dataclasses import dataclass, replace

from plan9_atoms import BYTE_GPRS, graph_arg
from plan9_flow import UnknownShape, require
from plan9_operators_recognize import (
    AT_LEAST,
    BELOW,
    EQUAL,
    REG,
    STACK,
    UNEQUAL,
    argv,
    prefix_full,
)


def reg(raw):
    # A high byte is a different slice of the register.
    raw = BYTE_GPRS.get(raw, raw)
    if re.fullmatch(REG, raw):
        return raw
    raise UnknownShape


def frame_slot(operand):
    symbol = operand.get("symbol", {})
    if (
        symbol.get("pseudo") == "FP"
        and not operand.get("index")
        and operand.get("base") in (None, "FP")
        and STACK.fullmatch("".join(operand["raw"].split()))
    ):
        return "".join(operand["raw"].split())


def slot_offset(slot):
    return int(STACK.fullmatch(slot)["offset"] or 0)


@dataclass(frozen=True)
class Value:
    kind: str
    offset: int = 0
    stream: str = ""
    pointer_chain: tuple = ()


@dataclass(frozen=True)
class Binding:
    value: Value
    sources: frozenset


@dataclass(frozen=True)
class Bounds:
    # n = remaining length and d = first mismatch (n when equal), relative to
    # the start of this iteration. Always 0 <= d <= n <= MaxInt.
    nlo: int = 0
    nhi: int = (1 << 63) - 1
    dlo: int = 0
    dhi: int = (1 << 63) - 1

    def intersect(self, axis, lo, hi):
        a = replace(
            self,
            **{
                axis + "lo": max(getattr(self, axis + "lo"), lo),
                axis + "hi": min(getattr(self, axis + "hi"), hi),
            },
        )
        a = replace(a, nlo=max(a.nlo, a.dlo), dhi=min(a.dhi, a.nhi))
        if a.nlo <= a.nhi and a.dlo <= a.dhi:
            return a

    def partition(self, axis, k, rel):
        limits = {"lt": (0, k - 1), "ge": (k, self.nhi), "eq": (k, k)}
        if rel == "ne":
            return [r for r in (self.intersect(axis, 0, k - 1), self.intersect(axis, k + 1, self.nhi)) if r]
        r = self.intersect(axis, *limits[rel])
        return [r] if r else []


def result_slot(slot, bases):
    # The existing prefix implementation takes two ABI0 slice headers and
    # returns one machine word. The caller still verifies the Go signature.
    return sorted(slot_offset(base) for base in bases) == [0, 24] and slot_offset(slot) == 48


def typed_operands(ins):
    """Check each bound AST operand against its explicit memory effect and register width."""
    op = ins["op"]
    for n, term in enumerate(ins["operands"]):
        if term["kind"] == "register" and term["register"] in BYTE_GPRS:
            require(op in {"CMPB", "MOVB"} or n == 0 and op in {"MOVBQZX", "MOVBLZX"})
        if term["kind"] != "memory" or op in {"LEAL", "LEAQ"}:
            continue
        width = 8 if op in {"MOVBLZX", "MOVBQZX"} else {"B": 8, "W": 16, "L": 32, "Q": 64}.get(op[-1])
        access = "write" if op.startswith("MOV") and n == 1 else "read"
        require(
            width
            and any(
                m["operand"] == n and m["width_bits"] == width and m["access"] == access
                for m in ins["memory"]
            )
        )


def word_proof(fn, blocks, flow, hit):
    (loop,) = [r for r in fn["regions"] if r["kind"] == "loop"]
    word_nodes = hit["source_atoms"][0]["instructions"]
    nodes = {i["id"]: i for b in blocks for i in b["instructions"]}
    load, xor, _, scan, shift = map(nodes.__getitem__, word_nodes)
    mask = reg(argv(xor)[1])
    require(flow.defs(xor["id"], mask) == {load["id"]})
    require(flow.defs(scan["id"], mask) == {xor["id"]} and flow.defs(shift["id"], mask) == {scan["id"]})
    branches, comparisons = [], []
    cursor = load["operands"][0]["index"]
    facts = hit["facts"]
    require(slot_offset(facts["n"]) == slot_offset(facts["left"]) + 8)
    by_slot = {argv(i)[0]: i for i in nodes.values() if len(argv(i)) == 2 and frame_slot(i["operands"][0])}
    fixed = {argv(by_slot[s])[1]: by_slot[s]["id"] for s in (facts["left"], facts["right"])}
    limit = argv(by_slot[facts["n"]])[1]
    for b in blocks:
        code = b["instructions"]
        if code[-1]["op"] in AT_LEAST | BELOW | EQUAL | UNEQUAL:
            j, cond = code[-1], code[-2]
            flags = j["reads"]
            require(flags and all(flow.defs(j["id"], f) == {cond["id"]} for f in flags))
            comparisons.append(cond["id"])
            branches.append(j["id"])
        for i in code:
            a = argv(i)
            for operand in i["operands"]:
                base = operand.get("base")
                if base in fixed:
                    require(flow.defs(i["id"], base) == {fixed[base]})
            if i["op"] in {"CMPB", "CMPW", "CMPL"} and i["operands"][0].get("index"):
                loaded = reg(a[1])
                require(loaded not in {*fixed, cursor, limit})
                require(flow.defs(i["id"], loaded) == {code[0]["id"]})
    # Each iteration starts with exactly the prologue's values or the pair of
    # updates at the latch. A count left over from another loop cannot guard
    # the two word-sized loads.
    block_code = {b["id"]: b["instructions"] for b in blocks}
    require(len(loop["back_edges"]) == 1)
    back = loop["back_edges"][0]
    latch, header = (fn["id"] + "/" + back[k] for k in ("from", "to"))
    induction = set()
    require(set(loop["loop_carried"]) - {"@memory"} == {cursor, limit})
    for v in (cursor, limit):
        require(flow.carried(latch, header, v))
        initial = {i["id"] for i in block_code[fn["entry"]] if v in i["writes"]}
        changes = {i["id"] for i in block_code[back["from"]] if v in i["writes"]}
        require(len(initial) == len(changes) == 1)
        induction.update(changes)
        for block in loop["blocks"]:
            sources = initial | changes
            for i in block_code[block]:
                if v in i["reads"]:
                    require(flow.defs(i["id"], v) == sources)
                if v in i["writes"]:
                    sources = {i["id"]}
    returns = [b["instructions"][-2] for b in blocks if b["instructions"][-1]["op"] == "RET"]
    require(len(returns) == 1)
    out = returns[0]
    require(result_slot(facts["return"], [facts["left"], facts["right"]]))
    require(reg(argv(out)[0]) == cursor)
    origins = flow.defs(out["id"], cursor)
    expected = {i["id"] for i in nodes.values() if cursor in i["writes"]}
    require(expected and origins == expected)
    hit["result_flow"] = {
        "kind": "first-difference-index",
        "destination": "abi-result",
        "comparisons": comparisons,
        "branches": branches,
        "induction": sorted(induction),
        "writes": [out["id"]],
        "reaching_results": sorted(origins),
    }
    return hit


class ByteLoop:
    def __init__(self, fn, blocks, flow, edges, loop):
        self.fn, self.flow, self.edges, self.loop = fn, flow, edges, loop
        self.code = {b["id"]: b["instructions"] for b in blocks}
        self.header = loop["header"]
        self.visited = set()
        self.bases = set()
        self.limit = None
        self.seed = {}
        self.compares, self.branches, self.writes = set(), set(), set()
        self.outputs, self.back_defs, self.pointer_loads = set(), set(), set()
        self.reaching_results = set()
        self.steps = 0

    def initial(self):
        block = self.fn["entry"]
        while block != self.header:
            require(block in self.code and block not in self.visited)
            self.visited.add(block)
            for i in self.code[block]:
                op, a = i["op"], argv(i)
                if op in {"JMP", "NOP"}:
                    continue
                require(len(a) == 2)
                dst = reg(a[1])
                slot = frame_slot(i["operands"][0])
                if slot and op == "MOVQ":
                    field = STACK.fullmatch(slot)["field"]
                    if field.endswith("_base"):
                        self.bases.add(slot)
                        v = Value("base", stream=slot)
                    elif field.endswith("_len"):
                        require(self.limit in {None, slot})
                        self.limit = slot
                        v = Value("end")
                    else:
                        require(slot_offset(slot) == 48)
                        self.pointer_loads.add(i["id"])
                        v = Value("output", stream=slot)
                elif (op in {"XORQ", "XORL", "SUBQ", "SUBL"} and a[0] == a[1]) or (
                    op == "MOVQ" and graph_arg("imm32", i["args"][0], i["operands"][0]) == {"imm": 0}
                ):
                    v = Value("zero")
                elif op == "MOVQ":
                    v = self.read(self.seed, i, a[0])
                else:
                    raise UnknownShape
                if v.kind == "output":
                    v = replace(v, pointer_chain=(*v.pointer_chain, i["id"]))
                self.seed[dst] = Binding(v, frozenset({i["id"]}))
            outgoing = self.edges[block]
            require(len(outgoing) == 1 and set(outgoing) <= {"next", "jump"})
            block = next(iter(outgoing.values()))
        require(self.limit and len(self.bases) == 2)
        base_fields = {STACK.fullmatch(b)["field"]: b for b in self.bases}
        left = base_fields.get(STACK.fullmatch(self.limit)["field"][:-4] + "_base")
        require(left and slot_offset(self.limit) == slot_offset(left) + 8)
        a, b = sorted(slot_offset(s) for s in self.bases)
        require(a >= 0 and b >= a + 24)
        carried = set(self.loop["loop_carried"])
        cursors = [k for k, v in self.seed.items() if v.value.kind == "zero" and k in carried]
        require(len(cursors) == 1)
        self.cursor = cursors[0]
        self.seed[self.cursor] = replace(self.seed[self.cursor], value=Value("position"))
        return left

    def read(self, env, ins, name):
        key = reg(name)
        require(key in env)
        binding = env[key]
        require(binding.sources and binding.sources <= self.flow.defs(ins["id"], key))
        return binding.value

    def operand(self, env, i, n, bounds):
        o = i["operands"][n]
        if o["kind"] == "register":
            return self.read(env, i, o["register"])
        if o["kind"] == "immediate":
            literal = graph_arg("imm32", i["args"][n], o)
            require(literal is not None)
            return Value("constant", literal["imm"])
        require(o["kind"] == "memory" and o.get("scale") == 1 and not o.get("symbol") and not o.get("shift"))
        vals = [self.read(env, i, o.get(key, "")) for key in ("base", "index")]
        require({v.kind for v in vals} == {"base", "position"})
        position = next(v for v in vals if v.kind == "position").offset + o.get("offset", 0)
        require(0 <= position < bounds.nlo)
        return Value("byte", position, next(v.stream for v in vals if v.kind == "base"))

    def condition(self, ins, env, bounds):
        left, right = (self.operand(env, ins, n, bounds) for n in (0, 1))
        if ins["op"] == "CMPB":
            require(
                left.kind == right.kind == "byte"
                and left.stream != right.stream
                and left.offset == right.offset
                and bounds.dlo >= left.offset
            )
            self.compares.add(ins["id"])
            # The bytes differ iff the first mismatch is at this offset.
            return "byte", left.offset, False
        require(ins["op"] == "CMPQ" and {left.kind, right.kind} == {"position", "end"})
        pos, end = (left, right) if left.kind == "position" else (right, left)
        return "bound", pos.offset - end.offset, left == pos

    def branch_paths(self, i, flags, outgoing, bounds):
        op, node = i["op"], i["id"]
        used = i["reads"]
        require(used and all(f in flags and self.flow.defs(node, f) == {flags[f][1]} for f in used))
        conditions = {flags[f][0] for f in used}
        require(len(conditions) == 1)
        kind, k, reversed_cmp = conditions.pop()
        if kind == "byte":
            require(op in EQUAL | UNEQUAL)
            rel = "ge" if op in EQUAL else "lt"
            axis, k = "d", k + 1
        else:
            axis = "n"
            if op in EQUAL | UNEQUAL:
                rel = "eq" if op in EQUAL else "ne"
            elif reversed_cmp:  # idx < end iff n >= offset+1
                k += 1
                rel = "ge" if op in BELOW else "lt"
            else:
                rel = "lt" if op in BELOW else "ge"
        opposite = {"lt": "ge", "ge": "lt", "eq": "ne", "ne": "eq"}[rel]
        self.branches.add(node)
        return [
            (outgoing[edge], b)
            for edge, sense in (("taken", rel), ("fallthrough", opposite))
            for b in bounds.partition(axis, k, sense)
        ]

    def store_result(self, i, env, value):
        terms = i["operands"]
        slot = frame_slot(terms[1])
        if slot:
            require(not self.pointer_loads and result_slot(slot, self.bases))
            destination = "abi-result"
        else:
            address = terms[1]
            require(
                address.get("base")
                and not any(address.get(k) for k in ("index", "offset", "symbol", "shift", "scale"))
            )
            pointer = self.read(env, i, address["base"])
            require(pointer.kind == "output" and result_slot(pointer.stream, self.bases))
            self.pointer_loads.update(pointer.pointer_chain)
            slot, destination = pointer.stream, "out-pointer"
        require(terms[0]["kind"] == "register")
        self.reaching_results.update(env[reg(terms[0]["register"])].sources)
        self.writes.add(i["id"])
        return value, slot, destination

    def run(self, seed):
        pending = [(self.header, seed, {}, Bounds(), None, frozenset())]
        while pending:
            block, env, flags, bounds, output, seen = pending.pop()
            self.steps += 1
            require(self.steps <= 8 * len(self.code) + 512 and block not in seen)
            seen = seen | {block}
            self.visited.add(block)
            env, flags = env.copy(), flags.copy()
            outgoing = self.edges[block]
            last = self.code[block][-1]["op"]
            require(bool(outgoing) == (last != "RET"))
            require(("taken" in outgoing) == (last in EQUAL | UNEQUAL | AT_LEAST | BELOW))
            paths = [(t, bounds) for t in outgoing.values()]
            for i in self.code[block]:
                op, a, terms = i["op"], argv(i), i["operands"]
                node = i["id"]
                # An output pointer may alias a source. Only a terminal write
                # after every read is eligible for a register-output block.
                require(output is None or not i["memory"])
                if op in {"CMPB", "CMPQ"}:
                    predicate = self.condition(i, env, bounds)
                    flags = {f: (predicate, node) for f in i["writes"]}
                    continue
                if op in EQUAL | UNEQUAL | AT_LEAST | BELOW:
                    paths = self.branch_paths(i, flags, outgoing, bounds)
                    continue
                if op == "RET":
                    require(output is not None and not outgoing)
                    value, slot, destination = output
                    exact_pos = value.kind == "position" and bounds.dlo == bounds.dhi == value.offset
                    exact_end = value == Value("end") and bounds.dlo == bounds.nhi
                    require(exact_pos or exact_end)
                    self.outputs.add((slot, destination))
                    continue
                if op in {"JMP", "NOP"}:
                    continue
                for f in i["writes"]:
                    flags.pop(f, None)
                if op in {"MOVB", "MOVBQZX", "MOVBLZX", "MOVQ"}:
                    source_slot = frame_slot(terms[0])
                    if op == "MOVQ" and source_slot and result_slot(source_slot, self.bases):
                        require(terms[1]["kind"] == "register")
                        self.pointer_loads.add(node)
                        value = Value("output", stream=source_slot)
                    else:
                        value = self.operand(env, i, 0, bounds)
                        if terms[0]["kind"] == "memory":
                            require(op in {"MOVB", "MOVBQZX", "MOVBLZX"})
                    if op != "MOVQ":
                        require(value.kind == "byte")
                    if terms[1]["kind"] == "memory":
                        require(op == "MOVQ" and output is None)
                        output = self.store_result(i, env, value)
                        continue
                    require(terms[1]["kind"] == "register")
                    dst = reg(a[1])
                    # Byte-only temporaries cannot supply an address or an int
                    # result, including a MOVB overwriting the low part of one.
                elif op == "LEAQ":
                    o = terms[0]
                    require(
                        o["kind"] == "memory" and o.get("base") and not o.get("index") and not o.get("symbol")
                    )
                    dst = reg(a[1])
                    v = self.read(env, i, o["base"])
                    require(v.kind == "position")
                    value = replace(v, offset=v.offset + o.get("offset", 0))
                elif op in {"INCQ", "ADDQ"}:
                    dst = reg(a[-1])
                    v = self.read(env, i, dst)
                    require(v.kind == "position")
                    count = graph_arg("imm32", i["args"][0], terms[0]) if op == "ADDQ" else {"imm": 1}
                    require(count is not None)
                    k = count["imm"]
                    require(isinstance(k, int) and 0 < k <= 65536)
                    value = replace(v, offset=v.offset + k)
                else:
                    raise UnknownShape
                require(value.kind != "position" or 0 <= value.offset <= 65536)
                if value.kind == "output":
                    value = replace(value, pointer_chain=(*value.pointer_chain, node))
                env[dst] = Binding(value, frozenset({node}))
            for dest, new_bounds in paths:
                if dest != self.header:
                    pending.append((dest, env, flags, new_bounds, output, seen))
                    continue
                require(output is None and ({"from": block, "to": dest} in self.loop["back_edges"]))
                require(
                    self.flow.carried(self.fn["id"] + "/" + block, self.fn["id"] + "/" + dest, self.cursor)
                )
                cur = env[self.cursor]
                require(cur.value.kind == "position" and 0 < cur.value.offset <= new_bounds.dlo)
                # Header invariants must still refer to exactly the same values.
                require(all(env[k] == v for k, v in seed.items() if k != self.cursor))
                self.back_defs.update(cur.sources)

    def prove(self):
        left = self.initial()
        self.run(self.seed)
        require(self.back_defs)
        # Recheck header reads with definitions from every feasible back edge.
        carried = dict(self.seed)
        prior = carried[self.cursor]
        carried[self.cursor] = replace(prior, sources=prior.sources | self.back_defs)
        self.run(carried)
        require(self.visited == self.code.keys() and len(self.outputs) == 1 and self.compares)
        slot, destination = next(iter(self.outputs))
        output_fact = "writeback_slot" if destination == "out-pointer" else "return"
        return {
            "family": "bounded-first-difference",
            "scope": "function",
            "blocks": list(self.code),
            "requirements": ["both-readable-for-n"],
            "facts": {
                "left": left,
                "right": next(iter(self.bases - {left})),
                "n": self.limit,
                output_fact: slot,
                "tail": "bounded-byte-lanes",
            },
            "result_flow": {
                "kind": "first-difference-index",
                "destination": destination,
                "pointer_loads": sorted(self.pointer_loads),
                "comparisons": sorted(self.compares),
                "branches": sorted(self.branches),
                "induction": sorted(self.back_defs),
                "writes": sorted(self.writes),
                "reaching_results": sorted(self.reaching_results),
            },
        }


def recognize(fn, blocks, flow):
    if fn.get("goarch") != "amd64":
        return
    loops = [r for r in fn["regions"] if r["kind"] == "loop"]
    if len(loops) != 1 or not any(i["op"] == "CMPB" for b in blocks for i in b["instructions"]):
        return
    try:
        transfers = flow.transfers(fn, blocks)
        require(transfers)
        edges = {b: {k: t for k, t in dest.items() if t is not None} for b, dest in transfers.items()}
        for b in blocks:
            for i in b["instructions"]:
                typed_operands(i)
        word = prefix_full(fn, blocks)
        if word:
            return word_proof(fn, blocks, flow, word)
        return ByteLoop(fn, blocks, flow, edges, loops[0]).prove()
    except UnknownShape:
        return
