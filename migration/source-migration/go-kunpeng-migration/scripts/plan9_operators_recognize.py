"""Recognize closed computations in a Plan 9 CPG. Labels and symbols are never lookup keys."""

import re

REG = r"(?:[ABCD]X|[SD]I|BP|R(?:[89]|1[0-5]))"
ADDR = re.compile(
    rf"(?P<offset>-?(?:0[xX][0-9a-fA-F]+|\d+))?\((?P<base>{REG})\)\((?P<index>{REG})\*(?P<scale>[1248])\)"
)
STACK = re.compile(r"(?P<field>[\w·]+)(?P<offset>[+-]\d+)?\(FP\)")
EQUAL = {"JZ", "JE", "JEQ"}
UNEQUAL = {"JNE", "JNZ"}
BELOW = {"JB", "JC", "JCS", "JNAE", "JLO"}
AT_LEAST = {"JAE", "JNC", "JCC", "JNB", "JHS"}
MOVES = {
    "MOVSD": 8,
    "MOVUPD": 16,
    "MOVUPS": 16,
    "MOVOU": 16,
    "MOVSS": 4,
    "MOVL": 4,
    "MOVQ": 8,
    "MOVW": 2,
    "MOVB": 1,
}
ELEM = {
    "ADDSD": ("f64-add-constant", 8, 8),
    "ADDPD": ("f64-add-constant", 8, 16),
    "MULSD": ("f64-multiply-constant", 8, 8),
    "MULPD": ("f64-multiply-constant", 8, 16),
    "ADDSS": ("vector-add-f32", 4, 4),
    "ADDPS": ("vector-add-f32", 4, 16),
    "XORB": ("byte-xor", 1, 1),
    "PXOR": ("byte-xor", 1, 16),
    "XORQ": ("byte-xor", 1, 8),
    "ANDB": ("bytes-and", 1, 1),
    "PAND": ("bytes-and", 1, 16),
    "ANDQ": ("bytes-and", 1, 8),
    "ORB": ("bytes-or", 1, 1),
    "POR": ("bytes-or", 1, 16),
    "ORQ": ("bytes-or", 1, 8),
}


def argv(ins):
    return tuple(re.sub(r"\s+", "", text) for text in ins["args"])


def addr(s):
    m = ADDR.fullmatch(s)
    return (m["base"], m["index"], int(m["scale"]), int(m["offset"] or "0", 0)) if m else None


def immediate(s):
    if not re.fullmatch(r"\$-?(?:0[xX][0-9a-fA-F]+|\d+)", s):
        return None
    return int(s[1:], 0)


def branch(graph, block, kind):
    targets = [e.get("to") for e in graph["edges"] if e["from"] == block and e["kind"] == kind]
    return targets[0] if len(targets) == 1 else None


def stack_copy(ins, target=None):
    args = argv(ins)
    if len(args) == 2 and STACK.fullmatch(args[0]) and (target is None or args[1] == target):
        return args


def counted_map(block):
    """Symbolically execute one unrolled load/op/store iteration.

    Every byte written must be accounted for, and its read(s) use precisely the
    same offset. Unknown instructions, a duplicated write, gaps in the unroll,
    a cross-lane shuffle, or a recurrence in the result disqualify the shape.
    """
    code = block["instructions"]
    if len(code) < 4:
        return
    # Separate the induction and latch from the per-element dataflow.
    latch = code[-1]["op"]
    if latch in {"LOOP", "LOOPQ"}:
        body, adjust = code[:-2], code[-2]
        counter = "CX"
    elif latch in BELOW | {"JL", "JLT", "JNE", "JNZ"} and code[-2]["op"] in {"CMPQ", "CMPL"}:
        body, adjust = code[:-3], code[-3]
        counter = None
    else:
        return
    a = argv(adjust)
    if adjust["op"] in {"INCQ", "INCL"} and len(a) == 1:
        step, index = 1, a[0]
    elif adjust["op"] in {"ADDQ", "ADDL"} and len(a) == 2 and immediate(a[0]) is not None:
        step, index = immediate(a[0]), a[1]
    else:
        return
    if not counter:
        cmp_args = argv(code[-2])
        if len(cmp_args) != 2 or cmp_args[0] != index or not re.fullmatch(REG, cmp_args[1]):
            return
        counter = cmp_args[1]
    if not re.fullmatch(REG, index) or counter == index or step <= 0:
        return
    registers, stores = {}, []
    used = set()

    def read(raw, width, instruction):
        location = addr(raw)
        if location:
            return ("load", location, width, frozenset([instruction]))
        if raw in registers:
            return registers[raw]
        if re.fullmatch(r"(?:[XYZ]\d+|[ABCD][LH]|" + REG + ")", raw):
            return ("input", raw, width, frozenset())
        return ("unknown", raw, width, frozenset())

    for ins in body:
        args, op, node = argv(ins), ins["op"], ins["id"]
        if len(args) != 2:
            return
        left, right = args
        if op in MOVES:
            width = MOVES[op]
            loc = addr(right)
            if loc:
                val = registers.get(left)
                if not val or val[0] != "op" or val[2] != width:
                    return
                stores.append((loc, val, width))
                used.update(val[-1] | {node})
            elif re.fullmatch(r"(?:[XYZ]\d+|[ABCD][LH]|" + REG + ")", right):
                val = read(left, width, node)
                registers[right] = (*val[:-1], val[-1] | {node})
            else:
                return
        elif op in ELEM:
            family, size, width = ELEM[op]
            first, second = read(right, width, node), read(left, width, node)
            if any(v[0] not in {"load", "input"} or v[2] != width for v in (first, second)):
                return
            registers[right] = ("op", family, width, (first, second), first[-1] | second[-1] | {node})
        else:
            return
    if used != {i["id"] for i in body} or not stores:
        return
    family = stores[0][1][1]
    # Derive element size from the operation, independent of unroll width.
    size = next(v[1] for v in ELEM.values() if v[0] == family)
    streams = None
    constants = []
    next_offset = 0
    for location, val, width in sorted(stores, key=lambda s: s[0][3]):
        dest, idx, scale, disp = location
        if idx != index or scale != size or disp != next_offset or val[1] != family:
            return
        next_offset += width
        reads = []
        for operand in val[3]:
            if operand[0] == "load":
                base, i, stride, offset = operand[1]
                if (i, stride, offset) != (idx, scale, disp):
                    return
                reads.append(base)
            else:
                constants.append(operand[1])
        shape = (dest, tuple(reads))
        if streams is not None and shape != streams:
            return
        streams = shape
    if next_offset != step * size:
        return
    dest, reads = streams
    if family in {"f64-add-constant", "f64-multiply-constant"}:
        if reads != (dest,) or len(constants) != len(stores):
            return
    elif len(reads) != 2 or constants or (family == "vector-add-f32" and dest not in reads):
        return
    # Address and induction registers must survive every element operation.
    protected = set(reads) | set(constants) | {dest, index, counter}

    def unit(reg):
        return reg[0] + "X" if re.fullmatch("[ABCD][LH]", reg) else reg

    if any(unit(argv(ins)[-1]) in protected for ins in body):
        return
    return {
        "family": family,
        "size": size,
        "dst": dest,
        "src": list(reads),
        "constant_regs": sorted(set(constants)),
        "step": step,
        "index": index,
        "counter": counter,
        "latch": latch,
    }


def broadcast_values(items):
    values = {}
    for ins in items:
        a, op = argv(ins), ins["op"]
        if len(a) == 2 and op == "MOVSD" and STACK.fullmatch(a[0]):
            values[a[1]] = (a[0], False)
        elif len(a) == 3 and op == "SHUFPD" and immediate(a[0]) == 0 and a[1] == a[2] and a[1] in values:
            values[a[2]] = (values[a[1]][0], True)
        elif len(a) == 2 and op in {"MOVUPS", "MOVUPD", "MOVOU"} and a[0] in values:
            values[a[1]] = values[a[0]]
        elif a and a[-1] in values:
            del values[a[-1]]
    return values


def f64_full(fn, reachable):
    """Recognize a quotient/remainder counted map with a shared scalar epilogue."""
    b = [(x["id"], x["instructions"]) for x in reachable]
    if len(b) != 7:
        return
    (entry, pre), (setup, init), (main, _), (check, test), (reset, move), (tail, _), (end, ret) = b
    if [i["op"] for i in pre[:3]] != ["MOVQ", "MOVQ", "CMPQ"] or len(pre) != 4 or pre[-1]["op"] not in EQUAL:
        return
    big, small = counted_map(reachable[2]), counted_map(reachable[5])
    if not big or not small or big["family"] not in {"f64-add-constant", "f64-multiply-constant"}:
        return
    if (
        any(big[k] != small[k] for k in ("family", "index", "counter", "dst", "src", "latch"))
        or small["step"] != 1
        or big["latch"] != "LOOP"
    ):
        return
    n, idx, base = big["counter"], big["index"], big["dst"]
    ptr, ln = stack_copy(pre[0], base), stack_copy(pre[1], n)
    if not ptr or not ln or len({idx, n, base}) != 3 or argv(pre[2]) != (n, "$0"):
        return
    if not ptr[0].split("+")[0].endswith("_base") or not ln[0].startswith(ptr[0].split("_base")[0] + "_len+"):
        return
    if len(init) < 6 or init[-1]["op"] not in EQUAL:
        return
    broadcast, counts = init[:-5], init[-5:]
    if any(i["op"] not in {"MOVSD", "SHUFPD", "MOVUPS", "MOVUPD", "MOVOU"} for i in broadcast):
        return
    if any(not re.fullmatch(r"X\d+", argv(i)[-1]) for i in broadcast):
        return
    vals = broadcast_values(broadcast)
    constants = big["constant_regs"] + small["constant_regs"]
    if (
        not constants
        or any(r not in vals or not vals[r][1] for r in big["constant_regs"])
        or any(r not in vals for r in constants)
    ):
        return
    if len({vals[r][0] for r in constants}) != 1:
        return
    if [i["op"] for i in counts[:4]] != ["XORQ", "MOVQ", "ANDQ", "SHRQ"]:
        return
    if argv(counts[0]) != (idx, idx) or len(argv(counts[1])) != 2:
        return
    rem = argv(counts[1])[1]
    step = big["step"]
    if step < 2 or step & (step - 1) or rem in {idx, n, base} or argv(counts[1]) != (n, rem):
        return
    if (
        len(argv(counts[2])) != 2
        or len(argv(counts[3])) != 2
        or argv(counts[2])[1] != rem
        or argv(counts[3])[1] != n
    ):
        return
    if immediate(argv(counts[2])[0]) != step - 1 or immediate(argv(counts[3])[0]) != step.bit_length() - 1:
        return
    if (
        len(test) != 2
        or test[0]["op"] != "CMPQ"
        or argv(test[0]) != (rem, "$0")
        or test[1]["op"] not in EQUAL
    ):
        return
    if (
        len(move) != 1
        or move[0]["op"] != "MOVQ"
        or argv(move[0]) != (rem, n)
        or len(ret) != 1
        or ret[0]["op"] != "RET"
    ):
        return
    branches = [
        (entry, end, setup),
        (setup, reset, main),
        (main, main, check),
        (check, end, reset),
        (tail, tail, end),
    ]
    if any(branch(fn, src, "taken") != t or branch(fn, src, "fallthrough") != f for src, t, f in branches):
        return
    if branch(fn, reset, "next") != tail:
        return
    return {
        "family": big["family"],
        "scope": "function",
        "blocks": [x[0] for x in b],
        "requirements": [],
        "facts": {
            "data": ptr[0],
            "n": ln[0],
            "constant": vals[constants[0]][0],
            "tail": "quotient-loop-and-remainder",
            "permits_empty": True,
        },
    }


def prefix_full(fn, blocks):
    """A guarded word-XOR/bit scan and descending power-of-two tails."""
    edges = {b["id"]: b for b in blocks}

    def follows(src, kind):
        return edges.get(branch(fn, src["id"], kind))

    entry = edges.get(fn["entry"])
    if not entry:
        return
    ins = entry["instructions"]
    if len(ins) != 6 or any(i["op"] != "MOVQ" for i in ins[:3]) or ins[3]["op"] not in {"XORL", "XORQ"}:
        return
    slots = [stack_copy(i) for i in ins[:3]]
    if not all(slots):
        return
    (left, lreg), (right, rreg), (length, n) = slots
    iregs = argv(ins[3])
    idx = iregs[0] if len(iregs) == 2 and iregs[0] == iregs[1] else None
    if (
        not idx
        or len({lreg, rreg, n, idx}) != 4
        or not all(re.fullmatch(REG, r) for r in (lreg, rreg, n, idx))
    ):
        return
    if (
        not left.split("+")[0].endswith("_base")
        or not right.split("+")[0].endswith("_base")
        or not length.startswith(left.split("_base")[0] + "_len+")
    ):
        return

    def cmpn(i, width):
        a = argv(i)
        return i["op"] in {"CMPL", "CMPQ"} and len(a) == 2 and a[0] == n and immediate(a[1]) == width

    if not cmpn(ins[-2], 8) or ins[-1]["op"] not in BELOW:
        return
    loop, guard = follows(entry, "fallthrough"), follows(entry, "taken")
    if not loop or not guard:
        return
    comp = loop["instructions"]
    if len(comp) != 3 or comp[0]["op"] != "MOVQ" or comp[1]["op"] != "XORQ" or comp[2]["op"] not in EQUAL:
        return
    largs, rargs = argv(comp[0]), argv(comp[1])
    if len(largs) != 2 or len(rargs) != 2:
        return
    mask = largs[1]
    if not re.fullmatch(REG, mask):
        return
    if (
        mask != rargs[1]
        or mask in {lreg, rreg, idx, n}
        or addr(largs[0]) != (lreg, idx, 1, 0)
        or addr(rargs[0]) != (rreg, idx, 1, 0)
    ):
        return
    mismatch, equal = follows(loop, "fallthrough"), follows(loop, "taken")
    if not mismatch or not equal:
        return
    m = mismatch["instructions"]
    e = equal["instructions"]
    if len(m) != 4 or m[0]["op"] not in {"TZCNTQ", "BSFQ"} or argv(m[0]) != (mask, mask):
        return
    if (
        m[1]["op"] not in {"SHRL", "SHRQ"}
        or len(argv(m[1])) != 2
        or argv(m[1])[1] != mask
        or immediate(argv(m[1])[0]) != 3
    ):
        return
    if m[2]["op"] not in {"LEAL", "LEAQ"} or argv(m[2]) != (f"({idx})({mask}*1)", idx) or m[3]["op"] != "JMP":
        return
    end = follows(mismatch, "jump")

    def advance(i, reg, k):
        return i["op"] in {"LEAL", "LEAQ"} and argv(i) == (f"{k}({reg})", reg)

    if (
        len(e) != 4
        or not advance(e[0], n, -8)
        or not advance(e[1], idx, 8)
        or not cmpn(e[2], 8)
        or e[3]["op"] not in AT_LEAST
    ):
        return
    if follows(equal, "taken") != loop or follows(equal, "fallthrough") != guard or not end:
        return
    covered = {b["id"] for b in (entry, loop, mismatch, equal, end)}
    for k, tag in ((4, "L"), (2, "W"), (1, "B")):
        if not guard:
            return
        gi = guard["instructions"]
        if len(gi) != 2 or not cmpn(gi[0], k) or gi[1]["op"] not in BELOW:
            return
        pair, following = follows(guard, "fallthrough"), follows(guard, "taken")
        if not pair or not following:
            return
        p = pair["instructions"]
        if len(p) != 3 or p[0]["op"] != "MOV" + tag or p[1]["op"] != "CMP" + tag or p[2]["op"] not in UNEQUAL:
            return
        la, ra = argv(p[0]), argv(p[1])
        if (
            len(la) != 2
            or len(ra) != 2
            or la[1] != ra[1]
            or addr(la[0]) != (lreg, idx, 1, 0)
            or addr(ra[0]) != (rreg, idx, 1, 0)
        ):
            return
        alias = lambda s: s[0] + "X" if re.fullmatch("[ABCD][LH]", s) else s
        if alias(la[1]) in {lreg, rreg, n, idx}:
            return
        if follows(pair, "taken") != following:
            return
        bump = follows(pair, "fallthrough")
        if not bump or follows(bump, "next") != following:
            return
        a = bump["instructions"]
        if k == 1:
            if len(a) != 1 or a[0]["op"] not in {"INCL", "INCQ"} or argv(a[0]) != (idx,):
                return
        elif len(a) != 2 or not advance(a[0], n, -k) or not advance(a[1], idx, k):
            return
        covered.update([guard["id"], pair["id"], bump["id"]])
        guard = following
    out = end["instructions"]
    if (
        guard != end
        or covered != set(edges)
        or len(out) != 2
        or out[0]["op"] != "MOVQ"
        or out[1]["op"] != "RET"
    ):
        return
    a = argv(out[0])
    if len(a) != 2 or a[0] != idx or not STACK.fullmatch(a[1]):
        return
    narrow = any(i["op"] in {"LEAL", "CMPL", "INCL"} for b in blocks for i in b["instructions"])
    return {
        "family": "bounded-first-difference",
        "scope": "function",
        "blocks": [b["id"] for b in blocks],
        "requirements": ["both-readable-for-n"] + (["count-fits-uint32"] if narrow else []),
        "source_atoms": [
            {"corpus_id": "S160", "instructions": [*(x["id"] for x in comp), m[0]["id"], m[1]["id"]]}
        ],
        "facts": {"left": left, "right": right, "n": length, "return": a[1], "tail": "bounded-4/2/1"},
    }


def integer_loop(fn, region):
    """Derive an arithmetic reduction from the selected natural loop.

    A result register and a loop counter can both carry state. A running store,
    saturation, carry consumer, body exit or extra operation changes the
    contract, so all operations in the iteration must be consumed below.
    """
    if len(region["blocks"]) != 1:
        return
    block = next(b for b in fn["blocks"] if b["id"] == region["header"])
    code = block["instructions"]
    if (
        len(code) < 4
        or code[-1]["op"] not in BELOW
        or code[-2]["op"] != "CMPQ"
        or code[-3]["op"] != "INCQ"
        or branch(fn, block["id"], "taken") != block["id"]
    ):
        return
    if len(argv(code[-3])) != 1:
        return
    idx = argv(code[-3])[0]
    counter = argv(code[-2])
    if len(counter) != 2 or counter[0] != idx or counter[1] == idx or not re.fullmatch(REG, counter[1]):
        return
    body = code[:-3]
    pairs = [argv(i) for i in body]
    ops = [i["op"] for i in body]
    family = None
    if ops == ["ADDQ"] and len(pairs[0]) == 2:
        source, acc = pairs[0]
        family = "u64-sum"
        size = 8
    elif (
        ops == ["MOVQ", "ADDQ"]
        and all(len(x) == 2 for x in pairs)
        and pairs[0][1] == pairs[1][0]
        and pairs[0][1] != pairs[1][1]
    ):
        source, acc = pairs[0][0], pairs[1][1]
        family = "u64-sum"
        size = 8
    elif (
        len(ops) == 5
        and ops[0] in {"MOVB", "MOVBQZX", "MOVBLZX"}
        and ops[1] == "CMPB"
        and ops[2] in {"SETEQ", "SETZ"}
        and ops[3] == "MOVBQZX"
        and ops[4] == "ADDQ"
        and [len(a) for a in pairs] == [2, 2, 1, 2, 2]
    ):
        (source, v), (a, b), (flag,), (tested, full), (term, acc) = pairs
        if v not in (a, b) or tested != flag or full != term or term == acc:
            return
        family = "byte-count-equal"
        size = 1
    elif ops in (
        ["MOVL", "CMPL", "CMOVLHI"],
        ["MOVL", "CMPL", "CMOVLGT"],
        ["MOVL", "CMPL", "CMOVLCS"],
        ["MOVL", "CMPL", "CMOVLLT"],
    ) and all(len(x) == 2 for x in pairs):
        (source, tmp), (a, b), (new, acc) = pairs
        if new != tmp or new == acc:
            return
        higher = ops[-1] in {"CMOVLHI", "CMOVLGT"}
        if (a, b) != ((new, acc) if higher else (acc, new)):
            return
        family = "u32-max" if ops[-1] in {"CMOVLHI", "CMOVLCS"} else "i32-max"
        size = 4
    if not family:
        return
    loc = addr(source)
    if not loc or loc[1:] != (idx, size, 0) or acc in {loc[0], idx, counter[1]} or not re.fullmatch(REG, acc):
        return
    control_regs = {loc[0], idx, counter[1], acc}
    # Reject aliases such as AL modifying AX in a live loop index.
    for i in body[:-1]:
        a = argv(i)
        if i["op"] == "CMPB" or i["op"] == "CMPL":
            continue
        dest = a[-1]
        dest = dest[0] + "X" if re.fullmatch(r"[ABCD][LH]", dest) else dest
        if dest in control_regs:
            return
    req = [
        "zero-or-contract-initializer",
        "iteration-count-and-start",
        "contiguous-readable-span",
        "only-final-result-observable",
        "resume-live-state",
    ]
    if family == "byte-count-equal":
        req.append("loop-invariant-needle")
    return {
        "family": family,
        "scope": "loop",
        "blocks": region["blocks"],
        "facts": {
            "base": loc[0],
            "index": idx,
            "count": counter[1],
            "accumulator": acc,
            "element_bits": size * 8,
        },
        "requirements": req,
    }


def bit_index_full(fn, blocks):
    """Bind a 64-bit index with an explicit zero sentinel through its CFG join."""
    if len(blocks) != 3:
        return
    by_id = {b["id"]: b for b in blocks}
    entry = by_id[fn["entry"]]
    code = entry["instructions"]
    if len(code) not in {2, 3} or code[-1]["op"] not in UNEQUAL:
        return
    scan = code[-2]
    if scan["op"] not in {"BSFQ", "BSRQ"} or len(argv(scan)) != 2:
        return
    source, dst = argv(scan)
    if not re.fullmatch(REG, dst):
        return
    if len(code) == 3:
        slot = stack_copy(code[0], source)
        if code[0]["op"] != "MOVQ" or not slot:
            return
        source = slot[0]
    if not STACK.fullmatch(source):
        return
    zero = by_id.get(branch(fn, entry["id"], "fallthrough"))
    join = by_id.get(branch(fn, entry["id"], "taken"))
    if not zero or not join or len(zero["instructions"]) != 1 or branch(fn, zero["id"], "next") != join["id"]:
        return
    fix = zero["instructions"][0]
    if (
        fix["op"] not in {"MOVQ", "MOVL"}
        or len(argv(fix)) != 2
        or immediate(argv(fix)[0]) != 64
        or argv(fix)[1] != dst
    ):
        return
    out = join["instructions"]
    if len(out) != 2 or out[0]["op"] != "MOVQ" or out[1]["op"] != "RET" or len(argv(out[0])) != 2:
        return
    val, result = argv(out[0])
    if val != dst or not STACK.fullmatch(result):
        return
    family = "u64-lowest-set-index" if scan["op"] == "BSFQ" else "u64-highest-set-index"
    return {
        "family": family,
        "scope": "function",
        "blocks": [b["id"] for b in blocks],
        "requirements": [],
        "facts": {"value": source, "result_slot": result, "zero_sentinel": 64},
        "source_atoms": [
            {
                "corpus_id": "S155" if scan["op"] == "BSFQ" else "S156",
                "instructions": [scan["id"], code[-1]["id"], fix["id"]],
            }
        ],
    }


def integer_full(fn, blocks):
    """Prove final-only contiguous sums/counts/max with a zero-count exit."""
    if len(blocks) not in {3, 4}:
        return
    by_id = {b["id"]: b for b in blocks}
    entry = by_id[fn["entry"]]
    pre = entry["instructions"]
    if len(pre) < 3 or pre[-1]["op"] not in EQUAL:
        return
    ret = by_id.get(branch(fn, entry["id"], "taken"))
    start = by_id.get(branch(fn, entry["id"], "fallthrough"))
    if not start or not ret or len(ret["instructions"]) != 2:
        return
    if len(blocks) == 4:
        header = by_id.get(branch(fn, start["id"], "next"))
        if not header:
            return
        init = pre[:-2] + start["instructions"]
    else:
        header = start
        init = pre[:-2]
    if branch(fn, header["id"], "fallthrough") != ret["id"]:
        return
    reg = next((r for r in fn["regions"] if r["kind"] == "loop" and r["blocks"] == [header["id"]]), None)
    if not reg:
        return
    red = integer_loop(fn, reg)
    if not red:
        return
    family = red["family"]
    if family == "i32-max":
        return  # signed maximum must start with an actual input or MinInt32
    shape = red["facts"]
    n, base, idx, acc = [shape[k] for k in ("count", "base", "index", "accumulator")]
    if len({n, base, idx, acc}) != 4:
        return
    guard = pre[-2]
    if (guard["op"], argv(guard)) not in {("CMPQ", (n, "$0")), ("TESTQ", (n, n))}:
        return
    env = {}
    pre_regs = {}
    for i in init:
        a = argv(i)
        if len(a) != 2 or not re.fullmatch(REG, a[1]) or a[1] in env:
            return
        if i["op"] in {"MOVQ", "MOVL", "MOVBQZX", "MOVBLZX"} and STACK.fullmatch(a[0]):
            env[a[1]] = a[0]
        elif (i["op"] in {"XORQ", "XORL"} and a[0] == a[1]) or (
            i["op"] in {"MOVQ", "MOVL"} and immediate(a[0]) == 0
        ):
            env[a[1]] = 0
        else:
            return
        if i in pre[:-2]:
            pre_regs[a[1]] = env[a[1]]
    if pre_regs.get(acc) != 0 or n not in pre_regs or env.get(idx) != 0:
        return
    ptr = env.get(base)
    count = env[n]
    if not isinstance(ptr, str) or not isinstance(count, str) or not ptr.split("+")[0].endswith("_base"):
        return
    if count.split("+")[0] != ptr.split("_base")[0] + "_len":
        return
    rs = ret["instructions"]
    args = argv(rs[0])
    if (
        len(args) != 2
        or args[0] != acc
        or not STACK.fullmatch(args[1])
        or rs[1]["op"] != "RET"
        or rs[0]["op"] != ("MOVL" if family == "u32-max" else "MOVQ")
    ):
        return
    required = []
    if family == "byte-count-equal":
        required = ["loop-invariant-needle"]
    return {
        "family": family,
        "scope": "function",
        "blocks": [b["id"] for b in blocks],
        "requirements": required,
        "facts": {"result_slot": args[1], "data": ptr, "count": count, "empty_result": 0},
    }


def contiguous_map_full(fn, blocks):
    """One scalar/packed map with an invariant SSA input and a single induction."""
    if len(blocks) not in (3, 4):
        return
    by_id = {b["id"]: b for b in blocks}
    e = by_id[fn["entry"]]
    zero = by_id.get(branch(fn, e["id"], "taken"))
    start = by_id.get(branch(fn, e["id"], "fallthrough"))
    if not zero or not start or [i["op"] for i in zero["instructions"]] != ["RET"]:
        return
    guard = e["instructions"]
    if len(guard) < 3 or guard[-1]["op"] not in EQUAL:
        return
    if len(blocks) == 4:
        loop = by_id.get(branch(fn, start["id"], "next"))
        if not loop:
            return
        init = guard[:-2] + start["instructions"]
    else:
        loop = start
        init = guard[:-2]
    m = counted_map(loop)
    if (
        not m
        or m["step"] != 1
        or m["latch"] not in BELOW
        or branch(fn, loop["id"], "taken") != loop["id"]
        or branch(fn, loop["id"], "fallthrough") != zero["id"]
    ):
        return
    n, idx = m["counter"], m["index"]
    if (guard[-2]["op"], argv(guard[-2])) not in {("TESTQ", (n, n)), ("CMPQ", (n, "$0"))}:
        return
    values = {}
    entry_regs = set()
    for ins in init:
        a = argv(ins)
        if len(a) != 2 or a[1] in values:
            return
        if ins["op"] in {"MOVQ", "MOVSD"} and STACK.fullmatch(a[0]):
            values[a[1]] = a[0]
        elif ins["op"] in {"XORQ", "XORL"} and a[0] == a[1] == idx:
            values[idx] = 0
        else:
            return
        if ins in guard[:-2]:
            entry_regs.add(a[1])
    if n not in entry_regs or values.get(idx) != 0:
        return
    streams = set(m["src"] + [m["dst"]])
    if not all(
        isinstance(values.get(key), str) and values[key].split("+")[0].endswith("_base") for key in streams
    ):
        return
    if not all(key in values for key in m["constant_regs"]):
        return
    family = m["family"]
    expected = values[m["dst"]].split("_base")[0] + "_len"
    if not isinstance(values[n], str) or values[n].split("+")[0] != expected:
        return
    required = (
        ["exact-or-disjoint-or-guard", "all-inputs-readable-for-destination-count"]
        if len(streams) > 1
        else []
    )
    if family == "vector-add-f32":
        required.append("bound-equals-minimum-input-length")
    return {
        "family": family,
        "scope": "function",
        "blocks": [b["id"] for b in blocks],
        "requirements": required,
        "facts": {
            "streams": {s: values[s] for s in sorted(streams)},
            "count": values[n],
            "constants": {s: values[s] for s in m["constant_regs"]},
        },
    }
