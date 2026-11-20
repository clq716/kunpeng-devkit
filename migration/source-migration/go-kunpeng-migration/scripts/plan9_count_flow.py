"""Prove an ABI0 byte equality count over all feasible paths of an indexed loop.

One induction step may span several basic blocks or consume several bytes.
At a back edge the count increment must equal the sum of the byte predicates
over exactly the consumed interval. At a return the interval must be exhausted.
"""

from __future__ import annotations

import re
from collections import Counter, deque
from copy import deepcopy
from dataclasses import dataclass, field

from plan9_atoms import BYTE_GPRS, graph_arg
from plan9_flow import UnknownShape, require
from plan9_operators_recognize import AT_LEAST, BELOW, EQUAL, REG, UNEQUAL

# Whether taking the branch means index < length. Both values are in
# [0, MaxInt] before every comparison, so signed relations are also valid.
BOUND_TESTS = {}
for direction, flags, more, done in (
    ("index-length", ("CF",), BELOW, AT_LEAST),
    ("index-length", ("SF", "OF"), {"JL", "JLT", "JNGE"}, {"JGE", "JNL"}),
    ("length-index", ("CF", "ZF"), {"JA", "JHI", "JNBE"}, {"JBE", "JLS", "JNA"}),
    ("length-index", ("ZF", "SF", "OF"), {"JG", "JGT", "JNLE"}, {"JLE", "JNG"}),
):
    BOUND_TESTS.update({op: (direction, flags, True) for op in more})
    BOUND_TESTS.update({op: (direction, flags, False) for op in done})


def register(a):
    name = a.get("register", "")
    name = BYTE_GPRS.get(name, name)
    require(a.get("kind") == "register" and re.fullmatch(REG, name))
    return name


def frame_slot(a):
    sym = a.get("symbol", {})
    if a.get("kind") == "memory" and sym.get("pseudo") == "FP" and not a.get("index") and not a.get("base"):
        return a.get("offset", 0)


@dataclass
class State:
    # The unknown R is the number of remaining bytes at the start of this
    # iteration. lo <= R <= hi. pos is the exact advance within the iteration.
    lo: int = 0
    hi: int | None = None
    pos: int = 0
    initial: bool = True
    stored: bool = False
    values: dict = field(default_factory=dict)  # CPG value -> (last writer, symbolic meaning)
    terms: Counter = field(default_factory=Counter)  # coefficient of [byte[k] == needle]
    known: dict = field(default_factory=dict)  # lane -> equality on this path
    conditions: set = field(default_factory=set)  # byte branches taken on this path
    constant: int = 0

    def prove_sum(self):
        # Do not materialize a range from an untrusted source immediate.
        require(self.pos <= len(self.known.keys() | self.terms.keys()))
        delta = self.constant
        for lane in self.known.keys() | self.terms.keys() | set(range(self.pos)):
            coeff = self.terms[lane] - int(0 <= lane < self.pos)
            if coeff:
                require(lane in self.known)
                delta += coeff * self.known[lane]
        require(delta == 0)

    def next_iteration(self):
        self.prove_sum()
        require(self.pos > 0 and self.lo >= self.pos and not self.stored)
        invariants = {
            r: pair
            for r, pair in self.values.items()
            if pair[1][0] in {"base", "length", "needle", "index", "count", "out-pointer"}
        }
        return State(
            lo=self.lo - self.pos,
            hi=None if self.hi is None else self.hi - self.pos,
            initial=False,
            values=invariants,
        )


class CountProof:
    def __init__(self, fn, blocks, flow):
        self.fn, self.flow = fn, flow
        self.blocks = {b["id"]: b for b in blocks}
        loops = [r for r in fn["regions"] if r["kind"] == "loop"]
        self.back = {(e["from"], e["to"]) for r in loops for e in r["back_edges"]}
        code = [i for b in blocks for i in b["instructions"]]
        require(self.back and any(i["op"] == "CMPB" for i in code))
        self.edges = flow.transfers(fn, blocks)
        require(self.edges is not None)
        addresses = set()
        stores = set()
        for i in code:
            for effect in i["memory"]:
                operand = i["operands"][effect["operand"]]
                slot = frame_slot(operand)
                if effect["access"] == "read":
                    if slot is None:
                        addresses.add((operand.get("base"), operand.get("index")))
                    continue
                require(
                    effect["access"] == "write"
                    and effect["width_bits"] == 64
                    and i["op"] == "MOVQ"
                    and effect["operand"] == 1
                )
                direct = slot == 32
                require(
                    direct
                    or (
                        slot is None
                        and operand.get("base")
                        and not operand.get("index")
                        and not operand.get("symbol")
                        and not operand.get("offset")
                    )
                )
                stores.add((register(i["operands"][0]), "abi-result" if direct else "out-pointer"))
        require(len(addresses) == len(stores) == 1)
        self.base, self.index = addresses.pop()
        self.acc, self.destination = stores.pop()
        require(self.base and self.index and len({self.base, self.index, self.acc}) == 3)
        self.slots, self.writes, self.cmps, self.updates = {}, set(), set(), set()
        self.pointer_loads, self.branches, self.induction = set(), set(), set()
        self.returned = self.recurred = False

    def read(self, s, i, key):
        require(key in s.values)
        producer, meaning = s.values[key]
        require(producer in self.flow.defs(i["id"], key))
        return meaning

    def operand(self, s, i, a):
        if a["kind"] == "register":
            return self.read(s, i, register(a))
        if a["kind"] == "immediate":
            literal = graph_arg("imm", a["raw"], a)
            require(literal is not None)
            return ("immediate", literal["imm"])
        require(a["kind"] == "memory")
        width = 64 if i["op"] == "MOVQ" else 8
        require(
            any(
                m["access"] == "read" and m["width_bits"] == width and i["operands"][m["operand"]] == a
                for m in i["memory"]
            )
        )
        slot = frame_slot(a)
        if slot is not None:
            name = a["symbol"].get("name", "")
            if slot == 0 and name.endswith("_base") and width == 64:
                tag = "base"
            elif slot == 8 and name.endswith("_len") and width == 64:
                tag = "length"
            elif slot == 24 and width == 8:
                tag = "needle"
            elif slot == 32 and width == 64 and self.destination == "out-pointer":
                tag = "out-pointer"
            else:
                raise UnknownShape
            self.slots[tag] = "".join(a["raw"].split())
            return (tag,)
        require(
            width == 8
            and not a.get("symbol")
            and a.get("base") == self.base
            and a.get("index") == self.index
            and a.get("scale") == 1
        )
        require(self.read(s, i, self.base) == ("base",) and self.read(s, i, self.index) == ("index",))
        lane = s.pos + a.get("offset", 0)
        require(0 <= lane < s.lo)
        return ("byte", lane)

    def assign(self, s, i, dst, value):
        reg = register(dst)
        roles = {self.index: "index", self.base: "base", self.acc: "count"}
        if value == ("immediate", 0) and reg in {self.index, self.acc}:
            require(s.initial and reg not in s.values)
            value = (roles[reg],)
        require(roles.get(reg, value[0]) == value[0])
        # Copying the accumulator or index to a scratch register would require
        # recording a snapshot of its value before the next update.
        if value[0] in {"index", "count"}:
            require(roles.get(reg) == value[0])
        if value == ("out-pointer",):
            # Regional projection must leave every materialization of the
            # observable store address in the host, including register copies.
            self.pointer_loads.add(i["id"])
        s.values[reg] = (i["id"], value)

    def predicate(self, s, i):
        args = i["operands"]
        left, right = [self.operand(s, i, a) for a in args]
        if i["op"] == "CMPB":
            require({left[0], right[0]} == {"byte", "needle"})
            self.cmps.add(i["id"])
            return ("equality", (left if left[0] == "byte" else right)[1])
        if i["op"] == "TESTQ":
            require(left == right == ("length",) and s.initial)
            return ("length-zero",)
        if left == ("length",) and right == ("immediate", 0) and s.initial:
            return ("length-zero",)
        if left == ("index",) and right == ("length",):
            return ("bound", s.pos, "index-length")
        require(left == ("length",) and right == ("index",))
        return ("bound", s.pos, "length-index")

    def step(self, s, i, block):
        op, args = i["op"], i["operands"]
        if op in {"NOP", "JMP", "JMPQ"}:
            return
        require(not s.stored)
        # A low-byte register is legitimate only in a byte source/destination.
        for n, a in enumerate(args):
            if a.get("register") in BYTE_GPRS:
                require(
                    op in {"MOVB", "CMPB", "SETEQ", "SETZ", "SETE"}
                    or (n == 0 and op in {"MOVBQZX", "MOVBLZX"})
                )
        pred = None
        if op in {"CMPB", "CMPQ", "TESTQ"}:
            pred = self.predicate(s, i)
        elif op == "MOVQ" and args[1]["kind"] == "memory":
            require(self.operand(s, i, args[0]) == ("count",) and s.lo == s.pos == s.hi)
            if self.destination == "out-pointer":
                require(self.read(s, i, args[1].get("base")) == ("out-pointer",))
            s.prove_sum()
            s.stored = True
            self.writes.add(i["id"])
            self.slots["result"] = "".join(args[1]["raw"].split())
        elif op in {"MOVQ", "MOVL", "MOVB", "MOVBLZX", "MOVBQZX"}:
            if args[0]["kind"] == args[1]["kind"] == "register":
                dst = register(args[1])
                if dst not in {self.index, self.acc, self.base} and not self.flow.uses(i["id"], dst):
                    s.values.pop(dst, None)
                    return
            value = self.operand(s, i, args[0])
            if op in {"MOVBLZX", "MOVBQZX"} and value[0] in {"bool8", "bool"}:
                value = ("bool", value[1])
            elif value[0] == "bool" and op == "MOVB":
                value = ("bool8", value[1])
            elif op != "MOVQ" and value[0] in {"index", "base", "length", "count", "out-pointer"}:
                raise UnknownShape
            if value[0] == "immediate":
                require(op in {"MOVQ", "MOVL"})
            self.assign(s, i, args[1], value)
        elif op in {"XORQ", "XORL"} and args[0] == args[1]:
            self.assign(s, i, args[1], ("immediate", 0))
        elif op in {"SETEQ", "SETZ", "SETE"}:
            test = self.read(s, i, "ZF")
            require(test[0] == "equality")
            self.assign(s, i, args[0], ("bool8", test[1]))
        elif op in {"INCQ", "ADDQ"}:
            reg = register(args[-1])
            role = self.read(s, i, reg)
            term = ("immediate", 1) if op == "INCQ" else self.operand(s, i, args[0])
            if role == ("index",):
                require(term[0] == "immediate" and 0 < term[1] <= s.lo - s.pos)
                s.pos += term[1]
                self.induction.add(i["id"])
            elif role == ("count",):
                if term == ("immediate", 1):
                    require(any(self.flow.control(c, self.fn["id"] + "/" + block) for c in s.conditions))
                    s.constant += 1
                else:
                    require(term[0] == "bool")
                    s.terms[term[1]] += 1
                self.updates.add(i["id"])
            else:
                raise UnknownShape
            self.assign(s, i, args[-1], role)
        else:
            raise UnknownShape
        for flag in set(i["writes"]) & {"ZF", "CF", "SF", "OF"}:
            s.values.pop(flag, None)
            if pred:
                s.values[flag] = (i["id"], pred)

    def branch(self, s, i, taken):
        self.branches.add(i["id"])
        op = i["op"]
        if op in EQUAL | UNEQUAL:
            p = self.read(s, i, "ZF")
            equal = taken == (op in EQUAL)
            if p[0] == "equality":
                lane = p[1]
                if lane in s.known and s.known[lane] != equal:
                    return False
                s.known[lane] = equal
                s.conditions.add(i["id"])
                return True
            bound = 0 if p[0] == "length-zero" else p[1]
            require(s.lo >= bound)
            more = not equal
        else:
            require(op in BOUND_TESTS)
            direction, flags, true_means_more = BOUND_TESTS[op]
            predicates = {self.read(s, i, flag) for flag in flags}
            require(len(predicates) == 1)
            p = predicates.pop()
            require(p[0] == "bound" and p[2] == direction)
            bound, more = p[1], taken == true_means_more
        if more:
            s.lo = max(s.lo, bound + 1)
        else:
            s.hi = bound if s.hi is None else min(bound, s.hi)
        return s.hi is None or s.lo <= s.hi

    def prove(self):
        pending = deque([(self.fn["entry"], State())])
        seen_headers = set()
        visited = 0
        while pending:
            block, s = pending.popleft()
            visited += 1
            require(visited <= 8192)  # cap exponential branch/path discovery
            code = self.blocks[block]["instructions"]
            edges = self.edges[block]
            for i in code:
                conditional = i is code[-1] and "taken" in edges
                if conditional:
                    require(not s.stored)
                elif i["op"] in {"RET", "RETQ"}:
                    require(s.stored and i is code[-1] and set(edges) == {"return"})
                    self.returned = True
                else:
                    self.step(s, i, block)
            if "return" in edges:
                require(code[-1]["op"] in {"RET", "RETQ"})
                continue
            for kind, nxt in edges.items():
                child = deepcopy(s) if conditional else s
                if conditional and not self.branch(child, code[-1], kind == "taken"):
                    continue
                if (block, nxt) in self.back:
                    for reg in (self.index, self.acc):
                        require(
                            self.flow.carried(self.fn["id"] + "/" + block, self.fn["id"] + "/" + nxt, reg)
                        )
                    child = child.next_iteration()
                    self.recurred = True
                    key = (nxt, child.lo, child.hi, tuple(sorted(child.values.items())))
                    if key in seen_headers:
                        continue
                    seen_headers.add(key)
                pending.append((nxt, child))
        require(self.returned and self.recurred and self.updates and self.cmps)
        require(self.slots["base"].split("_base")[0] == self.slots["length"].split("_len")[0])
        return {
            "family": "byte-count-equal",
            "scope": "function",
            "blocks": list(self.blocks),
            "requirements": [],
            "facts": {
                "result_slot": self.slots["result"],
                "data": self.slots["base"],
                "count": self.slots["length"],
                "needle": self.slots["needle"],
                "empty_result": 0,
            },
            "result_flow": {
                "kind": "equality-count",
                "destination": self.destination,
                "pointer_loads": sorted(self.pointer_loads),
                "writes": sorted(self.writes),
                "comparisons": sorted(self.cmps),
                "accumulations": sorted(self.updates),
                "branches": sorted(self.branches),
                "induction_updates": sorted(self.induction),
            },
        }


def recognize(fn, blocks, flow):
    if fn["goarch"] == "amd64":
        try:
            return CountProof(fn, blocks, flow).prove()
        except UnknownShape:
            return None
