"""Recognize a table-driven producer feeding a capacity-checked, ordered bit writer."""

from collections import defaultdict

from plan9_flow import UnknownShape, require
from plan9_vector_encoder_flow import proposals as vector_proposals


# Expressions use entry register identities and typed loads. Copies disappear and
# commutative dataflow can be scheduled in either operand order.
def expr(op, left, right):
    if op in {"and", "or", "add"}:
        left, right = sorted((left, right), key=repr)
    return op, left, right


def projection(word, shift, mask=None):
    value = expr("shr", word, shift) if shift else word
    return expr("and", value, mask) if mask is not None else value


def producer(code, roles, flow):
    values, defs, lookups = {}, {}, []
    source = roles["src"]
    input_word = None
    width = 0
    for ins in code:
        op, args = ins["op"], ins["operands"]
        require(len(args) == 2 and args[1]["kind"] == "register" and not ins["gaps"])
        dst, src = args[1]["register"], args[0]
        for reg in ins["reads"]:
            if reg in defs:
                require(flow.defs(ins["id"], reg) == {defs[reg]})
        old = values.get(dst, dst)
        if src["kind"] == "memory":
            require(op in {"MOVBQZX", "MOVL"} and not src.get("offset") and not src.get("symbol"))
            base, index = src.get("base"), src.get("index")
            require(base and values.get(base, base) == base)
            if index:
                require(op == "MOVL" and src.get("scale") == 4)
                value = ("lookup", base, values.get(index, index))
                lookups.append(value)
            else:
                require(base == source and input_word is None)
                width = 1 if op == "MOVBQZX" else 4
                input_word = value = ("input", width, base)
        else:
            if src["kind"] == "immediate":
                arg = src["value"]
            else:
                require(src["kind"] == "register")
                arg = values.get(src["register"], src["register"])
            if op in {"MOVL", "MOVQ"}:
                # A narrowing MOVL may only copy a quantity known to fit 32 bits.
                if op == "MOVL":
                    require(isinstance(arg, tuple) and arg[0] in {"input", "lookup", "shr", "and"})
                value = arg
            else:
                operators = {"SHRL": "shr", "ANDL": "and", "SHLQ": "shl", "ORQ": "or", "ADDQ": "add"}
                require(op in operators)
                if op == "SHLQ" and src["kind"] == "register":
                    require(src["register"] == "CX")
                if op in {"SHRL", "ANDL"}:
                    require(
                        src["kind"] == "immediate"
                        and isinstance(old, tuple)
                        and old[0] in {"input", "lookup", "shr", "and"}
                    )
                value = expr(operators[op], old, arg)
        values[dst], defs[dst] = value, ins["id"]

    code_value, length = values.get(roles["code"]), values.get(roles["length"])
    # The producer cannot disturb the writer or any cursor. A saved/restored
    # register may temporarily hold a variable shift count.
    for key in ("bits", "used", "dst", "capacity", "remaining", "src"):
        reg = roles[key]
        require(values.get(reg, reg) == reg)
    require(input_word and width == roles["stride"])
    require(all(values.get(base, base) == base for _, base, _ in lookups))

    def low_bits(index, word):
        if not isinstance(index, tuple) or index[0] != "and" or word not in index[1:]:
            return None
        mask = index[2] if index[1] == word else index[1]
        if type(mask) is int and 0 < mask <= 0x7FFFFFFF and mask & (mask + 1) == 0:
            return mask.bit_length()
        return None

    if width == 1:
        require(len(lookups) == 1)
        (entry,) = lookups
        require(entry[2] == input_word)
        split = low_bits(code_value, entry)
        require(split and length == projection(entry, split))
        return (
            "table-code-encode",
            {"literal_table": entry[1]},
            {
                "literal_shift": split,
                "literal_mask": (1 << split) - 1,
            },
        )

    require(len(lookups) == 2 and lookups[0][1] != lookups[1][1])

    def terms(value):
        if isinstance(value, tuple) and value[0] == "add":
            return terms(value[1]) + terms(value[2])
        return [value]

    widths = terms(length)
    for lit, dist in (lookups, lookups[::-1]):
        first = low_bits(lit[2], input_word)
        if not first:
            continue
        second = low_bits(dist[2], projection(input_word, first))
        if not second or first + second >= 32:
            continue
        lbits = next((v for v in widths if isinstance(v, tuple) and v[:2] == ("shr", lit)), None)
        if not lbits or type(lbits[2]) is not int or not 0 < lbits[2] < 32:
            continue
        split = lbits[2]
        dbits = projection(dist, 24)
        extra = projection(input_word, first + second)
        tail = expr("or", projection(dist, 0, 65535), expr("shl", extra, dbits))
        want = expr("or", projection(lit, 0, (1 << split) - 1), expr("shl", tail, lbits))
        sizes = [lbits, dbits, projection(dist, 16, 255)]
        if code_value == want and sorted(widths, key=repr) == sorted(sizes, key=repr):
            return (
                "packed-token-encode",
                {"literal_table": lit[1], "distance_table": dist[1]},
                {
                    "literal_shift": split,
                    "literal_mask": (1 << split) - 1,
                    "literal_index_mask": (1 << first) - 1,
                    "distance_index_shift": first,
                    "distance_index_mask": (1 << second) - 1,
                    "extra_shift": first + second,
                },
            )
    raise UnknownShape


def writer_block(code, pattern, roles, flow):
    require(len(code) == len(pattern))
    defs = {}
    for ins, form in zip(code, pattern):
        op, *operands = form.split()
        require(ins["op"] in op.split("|") and len(ins["operands"]) == len(operands))
        for token, arg in zip(operands, ins["operands"]):
            if token == "target":
                require(arg["kind"] == "symbol")
            elif token.startswith("$"):
                require(arg["kind"] == "immediate" and arg["value"] == int(token[1:]))
            elif token == "stride":
                require(arg["kind"] == "immediate" and arg["value"] in (1, 4))
                roles[token] = arg["value"]
            else:
                if token == "[dst]":
                    require(
                        arg["kind"] == "memory"
                        and not (arg.get("symbol") or arg.get("offset") or arg.get("index"))
                    )
                    token, value = "dst", arg.get("base")
                else:
                    require(arg["kind"] == "register")
                    value = arg["register"]
                require(value and roles.setdefault(token, value) == value)
        for reg in ins["reads"]:
            if reg in defs:
                require(flow.defs(ins["id"], reg) == {defs[reg]})
        defs.update({reg: ins["id"] for reg in ins["writes"]})


def region_transfers(fn, blocks, region, flow):
    """Check local instruction paths without inheriting unrelated effect gaps."""
    inside = set(region["blocks"])
    out = {bid: {} for bid in inside}
    for e in fn["edges"]:
        require(not e.get("unresolved_reason") or e["kind"] == "call")
        src, dst, kind = e["from"], e["to"], e["kind"]
        if src in inside:
            require(kind in {"next", "taken", "fallthrough"} and dst in blocks and kind not in out[src])
            out[src][kind] = dst
    for bid, destinations in out.items():
        code = blocks[bid]
        for index, following in enumerate(code[1:]):
            require(flow.successors(code[index]["id"]) == {following["id"]: "next"})
        end = code[-1]["id"]
        require(flow.successors(end) == {blocks[v][0]["id"]: k for k, v in destinations.items()})
        if "taken" in destinations:
            require(set(destinations) == {"taken", "fallthrough"})
            require(any(flow.control(end, fn["id"] + "/" + v) for v in destinations.values()))
    return out


def check_region_values(blocks, region, out, flow):
    """Confirm internal reaching definitions including writer phis and branch flags."""
    inside = set(region["blocks"])
    predecessors = defaultdict(set)
    for src, edges in out.items():
        for dst in edges.values():
            if dst in inside:
                predecessors[dst].add(src)
    outgoing = {bid: {} for bid in inside}
    ins = {}
    changed = True
    while changed:
        changed = False
        for bid in region["blocks"]:
            incoming = defaultdict(set)
            for previous in predecessors[bid]:
                for reg, origins in outgoing[previous].items():
                    incoming[reg].update(origins)
            ins[bid] = incoming
            result = dict(incoming)
            for op in blocks[bid]:
                for reg in op["writes"]:
                    result[reg] = {op["id"]}
            if outgoing[bid] != result:
                outgoing[bid] = result
                changed = True
    nodes = set(region["instructions"])
    for bid in inside:
        current = ins[bid]
        for op in blocks[bid]:
            for reg in op["reads"]:
                require(flow.defs(op["id"], reg) & nodes == current.get(reg, set()))
            for reg in op["writes"]:
                current[reg] = {op["id"]}


def mixed_encoders(fn, reached, flow):
    if fn["goarch"] != "amd64":
        return
    yield from vector_proposals(fn, reached, flow)
    loops = [r for r in fn["regions"] if r["kind"] == "loop" and len(r["blocks"]) == 7 and not r["gaps"]]
    if not loops:
        return
    blocks = {b["id"]: b["instructions"] for b in reached}
    for region in loops:
        try:
            out = region_transfers(fn, blocks, region, flow)
            head = region["header"]
            ready, room = out[head]["taken"], out[head]["fallthrough"]
            finish = out[room]["taken"]
            commit, bit = out[ready]["taken"], out[ready]["fallthrough"]
            put, flush = out[bit]["taken"], out[bit]["fallthrough"]
            require({head, ready, room, commit, bit, put, flush} == set(region["blocks"]))
            require(out[room]["fallthrough"] == ready and out[flush] == {"next": put})
            require(out[put] == {"taken": bit, "fallthrough": commit})
            require(
                out[commit] == {"taken": head, "fallthrough": finish} and finish not in region["blocks"]
            )
            require(
                all(
                    e["to"] == head or e["to"] not in region["blocks"] or e["from"] in region["blocks"]
                    for e in fn["edges"]
                )
            )
            roles = {}
            writer_block(
                blocks[head][-4:],
                ["MOVQ used total", "ADDQ length total", "CMPQ total $64", "JBE|JLS target"],
                roles,
                flow,
            )
            writer_block(blocks[room], ["CMPQ capacity $8", "JB|JCS|JLO target"], roles, flow)
            writer_block(blocks[ready], ["TESTQ length length", "JE|JZ|JEQ target"], roles, flow)
            writer_block(blocks[bit], ["CMPQ used $64", "JNE|JNZ target"], roles, flow)
            writer_block(
                blocks[flush],
                ["MOVQ bits [dst]", "ADDQ $8 dst", "SUBQ $8 capacity", "XORQ bits bits", "XORQ used used"],
                roles,
                flow,
            )
            writer_block(
                blocks[put],
                [
                    "MOVQ code tmp",
                    "ANDQ $1 tmp",
                    "SHLQ used tmp",
                    "ORQ tmp bits",
                    "SHRQ $1 code",
                    "INCQ used",
                    "DECQ length",
                    "JNE|JNZ target",
                ],
                roles,
                flow,
            )
            writer_block(
                blocks[commit], ["ADDQ stride src", "DECQ remaining", "JNE|JNZ target"], roles, flow
            )
            independent = {v for k, v in roles.items() if k not in ("total", "tmp", "stride")}
            require(
                len(independent) == len(roles) - 3
                and not independent.intersection([roles["tmp"], roles["total"]])
            )
            # CL is the only valid amd64 variable shift count for SHLQ.
            require(roles["used"] == "CX")
            family, tables, layout = producer(blocks[head][:-4], roles, flow)
            require(
                not independent.intersection(tables.values())
                and not {roles["tmp"], roles["total"]}.intersection(tables.values())
            )
            check_region_values(blocks, region, out, flow)
            source = set(region["instructions"])
            # Any additional observable temporary or flag would require a
            # different target continuation. Preserve only the advertised state.
            preserved = {roles[k] for k in ("bits", "used", "dst", "capacity", "remaining", "src")}
            for bid in region["blocks"]:
                for ins in blocks[bid]:
                    require(
                        all(
                            not (flow.uses(ins["id"], reg) - source)
                            for reg in set(ins["writes"]) - preserved
                        )
                    )
            for role in ("src", "remaining", "used", "bits", "dst", "capacity"):
                require(flow.carried(fn["id"] + "/" + commit, fn["id"] + "/" + head, roles[role]))
        except (UnknownShape, KeyError, IndexError):
            continue
        parts = (
            ["u8-indexed-u32-lookup", "packed-fields-extract", "bounded-code-concat"]
            if family == "table-code-encode"
            else ["packed-fields-extract", "u32-indexed-lookup", "bounded-code-concat"]
        )
        yield {
            "scope": "loop",
            "family": family,
            "blocks": region["blocks"],
            "instructions": region["instructions"],
            "facts": {
                "layout": layout,
                "roles": {**roles, **tables},
                "flush": "strictly-greater-than-64",
                "writer": "lsb-first",
            },
            "requirements": [
                "input-table-output-spans-and-aliases",
                "canonical-code-widths-and-writer-state",
                "encoder-entry-cursors-and-resume",
            ],
            "coverage": {
                "kind": "mixed-encoder-loop",
                "parts": parts + ["bitstream-append-lsb"],
                "implementation": {"preprocessing": "sve", "ordered_writer": "scalar"},
                "entry": head,
                "exit": finish,
                "consumption": {
                    "unit": "bytes" if family == "table-code-encode" else "uint32 tokens",
                    "tail": "predicated input, bounded by min(8, VL/4, remaining)",
                    "resume": "exact consumed and written counts plus pending bits and bit length",
                    "on_capacity": "stop before the first element requiring an unavailable 8-byte flush",
                    "on_width_guard": "resume original path at the start of the uncommitted batch",
                },
            },
        }
