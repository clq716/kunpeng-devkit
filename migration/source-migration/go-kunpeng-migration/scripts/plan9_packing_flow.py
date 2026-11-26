"""Prove register field/code computations and an ordered writer's concrete overflow diamond."""

import itertools
from collections import defaultdict
from dataclasses import dataclass, field

from plan9_flow import UnknownShape, require

FLAGS = {"CF", "ZF", "OF", "AF", "SF", "PF"}
FAMILIES = {"packed-fields-extract", "bounded-code-concat", "bitstream-append-lsb"}


def reg(operand):
    require(operand["kind"] == "register" and operand.get("register_class") == "general-purpose")
    return operand["register"]


def literal(operand):
    require(operand["kind"] == "immediate" and type(operand.get("value")) is int)
    return operand["value"]


def expr(op, first, second):
    # Values are immutable expressions over entry registers. Sort commutative
    # operands so harmless scheduling changes need no additional source pattern.
    if op in {"add", "or", "and"}:
        first, second = sorted((first, second), key=repr)
    return (op, first, second)


def input_reg(value):
    return isinstance(value, str)


@dataclass
class State:
    values: dict = field(default_factory=dict)
    definitions: dict = field(default_factory=dict)
    stores: list = field(default_factory=list)

    def copy(self):
        return State(self.values.copy(), self.definitions.copy(), self.stores.copy())

    def read(self, operand, ins, flow):
        if operand["kind"] == "immediate":
            return literal(operand)
        r = reg(operand)
        if r in self.definitions:
            require(flow.defs(ins["id"], r) == {self.definitions[r]})
        return self.values.get(r, r)

    def step(self, ins, width, flow):
        require(not ins["gaps"])
        args, op = ins["operands"], ins["op"]
        suffix = {32: "L", 64: "Q"}[width]
        require(op.endswith(suffix) and len(args) == 2)
        op = op[:-1]
        value = self.read(args[0], ins, flow)
        if args[1]["kind"] == "memory":
            address = args[1]
            require(
                op == "MOV"
                and width == 64
                and address.get("base")
                and address["base"] not in {"SP", "RSP", "FP", "SB"}
                and not any(address.get(k) for k in ("offset", "index", "shift", "symbol"))
            )
            base = address["base"]
            if base in self.definitions:
                require(flow.defs(ins["id"], base) == {self.definitions[base]})
            require(
                len(ins["memory"]) == 1
                and ins["memory"][0]["width_bits"] == 64
                and ins["memory"][0]["access"] == "write"
            )
            self.stores.append((self.values.get(base, base), value))
            return
        dest = reg(args[1])
        require(not ins["memory"] and dest in ins["writes"])
        if op != "MOV":
            require(op in {"ADD", "AND", "OR", "SHL", "SHR", "SUB"})
            value = expr(op.lower(), self.read(args[1], ins, flow), value)
        self.values[dest] = value
        self.definitions[dest] = ins["id"]


def usable_outputs(state, allowed, nodes, flow):
    for dest, source in state.definitions.items():
        if dest not in allowed and flow.uses(source, dest) - nodes:
            return False
    return True


def dead_flags(code, nodes, flow):
    return all(
        not (flow.uses(ins["id"], f) - nodes) for ins in code for f in FLAGS.intersection(ins["writes"])
    )


def linear(code, flow):
    return all(flow.successors(a["id"]) == {b["id"]: "next"} for a, b in itertools.pairwise(code))


def chunk(block, code, family, roles, extra, requirements):
    ids = [i["id"] for i in code]
    return {
        "family": family,
        "scope": "chunk",
        "blocks": [block["id"]],
        "instructions": ids,
        "subregion_id": ids[0].rsplit("/", 1)[1] + "-" + ids[-1].rsplit("/", 1)[1],
        "facts": {"role_registers": roles, **extra},
        "requirements": requirements,
        "coverage": {
            "kind": "register-computation",
            "consumption": {"elements": 1, "tail": "none"},
            "source_bindings": roles,
        },
    }


def field_split(state):
    for hi, val in state.values.items():
        if not (
            isinstance(val, tuple)
            and val[0] == "shr"
            and input_reg(val[1])
            and type(val[2]) is int
            and 0 < val[2] < 32
        ):
            continue
        _, src, split = val
        low = expr("and", src, (1 << split) - 1)
        for lo, value in state.values.items():
            if value == low:
                yield (
                    "packed-fields-extract",
                    {"word": src, "low": lo, "high": hi},
                    {
                        "split": split,
                        "element_bits": 32,
                    },
                    [],
                    {hi, lo},
                )


def code_concat(state):
    for dst, result in state.values.items():
        if not (isinstance(result, tuple) and result[0] == "or"):
            continue
        for first, shifted in (result[1:], result[1:][::-1]):
            if not (
                input_reg(first)
                and isinstance(shifted, tuple)
                and shifted[0] == "shl"
                and all(input_reg(s) for s in shifted[1:])
            ):
                continue
            _, second, first_len = shifted
            for total, value in state.values.items():
                if not (isinstance(value, tuple) and value[0] == "add" and first_len in value[1:]):
                    continue
                second_len = value[2] if first_len == value[1] else value[1]
                if not input_reg(second_len):
                    continue
                yield (
                    "bounded-code-concat",
                    {
                        "first": first,
                        "first_len": first_len,
                        "second": second,
                        "second_len": second_len,
                        "combined": dst,
                        "total": total,
                    },
                    {"element_bits": 32},
                    ["canonical-codewords-and-sum-at-most-32"],
                    {dst, total},
                )


VECTOR_OPS = {"VPSRLD": "shr", "VPANDD": "and", "VPSLLVD": "shl", "VPORD": "or", "VPADDD": "add"}


def broadcast_constant(ins, register, width, by_id, flow):
    producers = flow.defs(ins["id"], register)
    if len(producers) != 1:
        return
    broadcast = by_id.get(next(iter(producers)))
    if not broadcast or broadcast["op"] != "VPBROADCASTD" or broadcast["gaps"]:
        return
    src, dst = broadcast["operands"]
    if src["kind"] != "register" or dst.get("register") != width + register[1:]:
        return
    producers = flow.defs(broadcast["id"], src["register"])
    if (
        len(producers) == 1
        and (mov := by_id.get(next(iter(producers))))
        and mov["op"] == "MOVL"
        and mov["operands"][0].get("kind") == "immediate"
        and not mov["gaps"]
    ):
        return literal(mov["operands"][0]) & 0xFFFFFFFF, [mov["id"], broadcast["id"]]


def vector_matches(block, flow, by_id):
    code = block["instructions"]
    for start, first in enumerate(code):
        if first["op"] not in VECTOR_OPS:
            continue
        state = State()
        evidence = []
        width = first["operands"][-1].get("register", "")[:1]
        if width not in ("X", "Y", "Z"):
            continue
        lanes = {"X": 4, "Y": 8, "Z": 16}[width]
        for pos in range(start, min(start + 3, len(code))):
            ins = code[pos]
            op, operands = VECTOR_OPS.get(ins["op"]), ins["operands"]
            if not op or ins["gaps"] or ins["memory"] or len(operands) != 3:
                break
            values = []
            for arg in operands:
                r = arg.get("register", "")
                if arg.get("kind") == "immediate" and op == "shr" and not values:
                    values.append(literal(arg))
                elif len(r) > 1 and r[0] == width and r[1:].isdigit():
                    values.append("Z" + r[1:])
                else:
                    break
            if len(values) != 3:
                break
            a, b, dst = values
            if pos > start and flow.successors(code[pos - 1]["id"]) != {ins["id"]: "next"}:
                break
            if any(
                flow.defs(ins["id"], r) != {state.definitions[r]} for r in (a, b) if r in state.definitions
            ):
                break
            if op == "and":
                for i, val in enumerate(values[:2]):
                    if val not in state.definitions and (
                        c := broadcast_constant(ins, val, width, by_id, flow)
                    ):
                        values[i] = c[0]
                        evidence.extend(c[1])
            a, b = (state.values.get(r, r) for r in values[:2])
            state.values[dst] = expr(op, b, a)
            state.definitions[dst] = ins["id"]
            window = code[start : pos + 1]
            ids = {n["id"] for n in window}
            for query in (field_split, code_concat):
                for family, roles, extra, needs, allowed in query(state):
                    if dst not in allowed or not usable_outputs(state, allowed, ids, flow):
                        continue
                    m = chunk(
                        block,
                        window,
                        family,
                        roles,
                        {**extra, "source_lanes": lanes},
                        [*needs, "complete-source-lanes-and-zero-upper-results"],
                    )
                    m["coverage"]["consumption"]["elements"] = lanes
                    m["evidence"] = list(dict.fromkeys([*evidence, *m["instructions"]]))
                    yield m


def register_matches(block, flow):
    code = block["instructions"]
    # Only the data-independent shifts/masks or a complete two-result
    # concatenation can be claimed. Retain surrounding loads, stores and CFG.
    for start in range(len(code)):
        state = State()
        for stop in range(start, min(start + 6, len(code))):
            ins = code[stop]
            if stop > start and flow.successors(code[stop - 1]["id"]) != {ins["id"]: "next"}:
                break
            try:
                state.step(ins, 32, flow)
            except UnknownShape:
                break
            if stop - start < 2:
                continue
            window = code[start : stop + 1]
            nodes = {i["id"] for i in window}
            for query in (field_split, code_concat):
                for family, roles, extra, needs, allowed in query(state):
                    # The last instruction must produce a result and all external
                    # uses of a modified register must be supplied by a result.
                    if not (
                        set(ins["writes"]) & allowed
                        and dead_flags(window, nodes, flow)
                        and usable_outputs(state, allowed, nodes, flow)
                    ):
                        continue
                    yield chunk(block, window, family, roles, extra, needs)


def paths(fn, reached, flow):
    blocks = {b["id"]: b for b in reached}
    outgoing, incoming = defaultdict(dict), defaultdict(set)
    for edge in fn["edges"]:
        src, dst, kind = edge["from"], edge.get("to"), edge["kind"]
        if src not in blocks:
            continue
        if edge.get("unresolved_reason"):
            return  # Unknown interior entry.
        if kind in outgoing[src]:
            return
        outgoing[src][kind] = dst
        if dst:
            incoming[dst].add(src)

    def conditional(key, cmp_value, positive, negative):
        code = blocks[key]["instructions"]
        cmp, branch = code[-2:]
        require(cmp["op"] == "CMPQ" and literal(cmp["operands"][1]) == cmp_value)
        require(branch["op"] in positive | negative and not cmp["gaps"] and not branch["gaps"])
        require(all(flow.defs(branch["id"], flag) == {cmp["id"]} for flag in branch["reads"]))
        dest = outgoing[key]
        require(set(dest) == {"taken", "fallthrough"} and len(set(dest.values())) == 2)
        require(
            flow.successors(branch["id"]) == {blocks[b]["instructions"][0]["id"]: k for k, b in dest.items()}
        )
        require(any(flow.control(branch["id"], fn["id"] + "/" + d) for d in dest.values()))
        pair = (dest["taken"], dest["fallthrough"])
        return (pair if branch["op"] in positive else pair[::-1]), cmp

    def arm(key):
        e = outgoing[key]
        require(set(e) in ({"jump"}, {"next"}))
        kind, target = next(iter(e.items()))
        code = blocks[key]["instructions"]
        require(
            target in blocks
            and flow.successors(code[-1]["id"]) == {blocks[target]["instructions"][0]["id"]: kind}
        )
        require(not code[-1]["gaps"])
        if kind == "jump":
            require(code[-1]["op"] in {"JMP", "JMPQ"})
            code = code[:-1]
        return target, code

    for entry, head in blocks.items():
        code = head["instructions"]
        if len(code) < 4 or len(outgoing[entry]) != 2:
            continue
        try:
            (check, normal), count_cmp = conditional(entry, 64, {"JA", "JHI", "JNBE"}, {"JBE", "JLS", "JNA"})
            require(len(blocks[check]["instructions"]) == 2)
            (full, flush), capacity_cmp = conditional(check, 8, {"JB", "JLO", "JCS"}, {"JAE", "JCC", "JHS"})
            join, n = arm(normal)
            j1, f = arm(flush)
            j2, z = arm(full)
            keys = [entry, normal, check, flush, full]
            require(j1 == j2 == join and len({*keys, join}) == 6)
            for dst, source in ((normal, entry), (check, entry), (flush, check), (full, check)):
                require(incoming[dst] == {source})
            require(all(linear(blocks[k]["instructions"], flow) for k in keys))
            # The count calculation may follow unrelated initialization in this
            # block. Start only at the earliest instruction actually required.
            for pos in range(max(0, len(code) - 5), len(code) - 2):
                try:
                    state = State()
                    for i in code[pos:-2]:
                        state.step(i, 64, flow)
                    total = state.read(count_cmp["operands"][0], count_cmp, flow)
                    available = state.read(capacity_cmp["operands"][0], capacity_cmp, flow)
                    require(
                        isinstance(total, tuple)
                        and total[0] == "add"
                        and all(input_reg(v) for v in total[1:])
                        and input_reg(available)
                    )
                    ends = []
                    for ops in (n, f, z):
                        end = state.copy()
                        for i in ops:
                            end.step(i, 64, flow)
                        ends.append(end)
                    footprint = code[pos:] + [i for k in keys[1:] for i in blocks[k]["instructions"]]
                    yield keys, join, footprint, total, available, ends
                except UnknownShape:
                    continue
        except (UnknownShape, KeyError, ValueError, IndexError):
            continue


def writer_matches(fn, reached, flow):
    for keys, join, code, total, available, (normal, flush, full) in paths(fn, reached, flow):
        if normal.stores or full.stores or len(flush.stores) != 1:
            continue
        dst, stored = flush.stores[0]
        ids = {i["id"] for i in code}
        if not input_reg(dst) or not dead_flags(code, ids, flow):
            continue
        for bits, length in (total[1:], total[1:][::-1]):
            if normal.values.get(bits) != total or flush.values.get(bits) != expr("sub", total, 64):
                continue
            for word, value in normal.values.items():
                if stored != value or not (
                    isinstance(value, tuple) and value[0] == "or" and word in value[1:]
                ):
                    continue
                shifted = value[2] if value[1] == word else value[1]
                if not (
                    isinstance(shifted, tuple)
                    and shifted[0] == "shl"
                    and shifted[2] == bits
                    and input_reg(shifted[1])
                ):
                    continue
                src = shifted[1]
                if flush.values.get(word) != expr("shr", src, expr("sub", 64, bits)):
                    continue
                for consumed in normal.values:
                    if (normal.values[consumed], flush.values.get(consumed), full.values.get(consumed)) != (
                        1,
                        1,
                        0,
                    ):
                        continue
                    for written in normal.values:
                        if (normal.values[written], flush.values.get(written), full.values.get(written)) != (
                            0,
                            8,
                            0,
                        ):
                            continue
                        if any(full.values.get(r, r) != r for r in (word, bits)):
                            continue
                        roles = {
                            "dst": dst,
                            "available": available,
                            "word": word,
                            "bits": bits,
                            "code": src,
                            "length": length,
                            "consumed": consumed,
                            "written": written,
                        }
                        if len(set(roles.values())) != len(roles):
                            continue
                        if not all(
                            usable_outputs(end, {word, bits, written, consumed}, ids, flow)
                            for end in (normal, flush, full)
                        ):
                            continue
                        yield {
                            "family": "bitstream-append-lsb",
                            "scope": "chunk",
                            "blocks": keys,
                            "instructions": [i["id"] for i in code],
                            "facts": {"role_registers": roles},
                            "requirements": [
                                "normalized-writer-inputs-initial-bits-below-64",
                                "available-covers-unaliased-output",
                            ],
                            "coverage": {
                                "kind": "ordered-writer",
                                "resume": [join],
                                "source_bindings": roles,
                                "consumption": {"accepted": 1, "capacity-fallback": 0, "written": "0 or 8"},
                            },
                        }


def recognize(fn, reached, flow):
    active = {b["id"] for b in reached}
    if any(e["from"] in active and e.get("unresolved_reason") and e["kind"] != "call" for e in fn["edges"]):
        return  # An indirect transfer can enter a claimed instruction window.
    by_id = {i["id"]: i for b in reached for i in b["instructions"]}
    for block in reached:
        yield from register_matches(block, flow)
        yield from vector_matches(block, flow, by_id)
    yield from writer_matches(fn, reached, flow)


def check_bindings(match, component):
    if match["family"] == "packed-fields-extract":
        split = match["facts"].get("split")
        bound = component["bindings"]
        if split != bound.get("split") or ("complement" in bound and bound["complement"] != 32 - split):
            raise ValueError("Bound field positions differ from the source-proved split")
