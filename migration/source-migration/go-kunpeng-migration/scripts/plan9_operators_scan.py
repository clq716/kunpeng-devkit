"""Symbolic one-iteration proof for bounded byte scans with a forward scalar cursor."""

import re

from plan9_operators_recognize import (
    AT_LEAST,
    BELOW,
    EQUAL,
    REG,
    STACK,
    UNEQUAL,
    addr,
    argv,
    branch,
    immediate,
)


class UnknownShape(ValueError):
    pass


def require(ok):
    if not ok:
        raise UnknownShape


def word(reg):
    return reg[0] + "X" if re.fullmatch("[ABCD][LH]", reg) else reg


def parse_scan(fn, blocks):
    by_id = {b["id"]: b["instructions"] for b in blocks}
    entry = fn["entry"]
    env = {}
    cursor = None
    for ins in by_id[entry]:
        a = argv(ins)
        if ins["op"] == "JMP":
            continue
        require(len(a) == 2 and re.fullmatch(REG, word(a[1])) and word(a[1]) not in env)
        if ins["op"] in {"XORL", "XORQ"} and a[0] == a[1]:
            require(cursor is None)
            cursor = a[0]
            env[cursor] = ("cursor",)
        elif ins["op"] in {"MOVQ", "MOVBQZX", "MOVBLZX", "MOVB"} and STACK.fullmatch(a[0]):
            name = STACK.fullmatch(a[0])["field"]
            kind = "base" if name.endswith("_base") else "length" if name.endswith("_len") else "needle"
            require((kind == "needle") == (ins["op"] != "MOVQ"))
            env[word(a[1])] = (kind, name)
        else:
            raise UnknownShape
    require(cursor)
    header = branch(fn, entry, "next") or branch(fn, entry, "jump")
    require(header in by_id and len(by_id[header]) == 2)
    compare, test = by_id[header]
    a = argv(compare)
    require(
        compare["op"] == "CMPQ" and len(a) == 2 and a[0] == cursor and env.get(a[1], ("",))[0] == "length"
    )
    limit = env[a[1]][1]
    exhausted = branch(fn, header, "taken")
    body = branch(fn, header, "fallthrough")
    if test["op"] in BELOW:
        exhausted, body = body, exhausted
    else:
        require(test["op"] in AT_LEAST | EQUAL)
    require(exhausted in by_id and body in by_id)
    all_visited = {entry, header, exhausted}
    outputs = set()
    bases = set()
    variables = set()

    def value(raw, regs):
        if immediate(raw) is not None:
            return ("imm", immediate(raw))
        address = addr(raw)
        if address:
            base, idx, stride, off = address
            require(idx == cursor and stride == 1 and off == 0 and env.get(base, ("",))[0] == "base")
            bases.add(env[base][1])
            return ("byte", env[base][1])
        require(not raw.endswith("H"))
        reg = word(raw)
        require(reg in regs)
        return regs[reg]

    def returning(code, regs):
        require(len(code) == 2 and code[0]["op"] in {"MOVB", "MOVQ", "MOVL"} and code[1]["op"] == "RET")
        a = argv(code[0])
        require(len(a) == 2 and STACK.fullmatch(a[1]))
        outputs.add((code[0]["op"], a[1]))
        return ("return", value(a[0], regs))

    eof = returning(by_id[exhausted], env)

    def path(bid, regs, seen, advanced=False, budget=12):
        require(bid in by_id and bid not in seen and budget > 0)
        all_visited.add(bid)
        code = by_id[bid]
        new_regs = regs.copy()
        predicate = None
        if code[-1]["op"] == "RET":
            require(not advanced)
            return returning(code, regs)
        for pos, i in enumerate(code):
            a = argv(i)
            op = i["op"]
            if op in {"MOVB", "MOVBQZX", "MOVBLZX"}:
                require(
                    len(a) == 2 and re.fullmatch(REG, word(a[1])) and word(a[1]) not in env and not advanced
                )
                new_regs[word(a[1])] = value(a[0], new_regs)
            elif op in {"CMPB", "TESTB"}:
                require(len(a) == 2 and not advanced)
                predicate = (op, value(a[0], new_regs), value(a[1], new_regs))
            elif op == "INCQ" and a == (cursor,):
                require(not advanced)
                advanced = True
                predicate = None
            elif op.startswith("J"):
                require(pos == len(code) - 1)
                if op == "JMP":
                    dest = branch(fn, bid, "jump")
                    if dest == header:
                        require(advanced)
                        return ("next",)
                    return path(dest, new_regs, seen | {bid}, advanced, budget - 1)
                require(not advanced and predicate is not None)
                require(op in EQUAL | UNEQUAL | BELOW | AT_LEAST | {"JA", "JHI", "JBE", "JLS"})
                lhs, rhs = predicate[1:]
                if predicate[0] == "TESTB":
                    require(op in EQUAL | UNEQUAL and any(x[0] == "imm" for x in (lhs, rhs)))
                elif any(x[0] in {"needle", "byte"} for x in (lhs, rhs)) and all(
                    x[0] != "imm" for x in (lhs, rhs)
                ):
                    require(op in EQUAL | UNEQUAL and lhs != rhs)
                    variables.add(tuple(sorted((lhs, rhs))))
                yes = path(branch(fn, bid, "taken"), new_regs, seen | {bid}, False, budget - 1)
                no = path(branch(fn, bid, "fallthrough"), new_regs, seen | {bid}, False, budget - 1)
                return ("if", op, predicate, yes, no)
            else:
                raise UnknownShape
        dest = branch(fn, bid, "next")
        if dest == header:
            require(advanced)
            return ("next",)
        return path(dest, new_regs, seen | {bid}, advanced, budget - 1)

    tree = path(body, env, set())
    require(set(by_id) == all_visited and len(outputs) == 1 and 1 <= len(bases) <= 2 and len(variables) <= 2)
    require(limit[:-4] + "_base" in bases)
    if variables:
        require(all(any(v[0] == "byte" for v in pair) for pair in variables))
    output = next(iter(outputs))
    checks = sorted(variables)

    def evaluate(node, byte, bits):
        if node[0] != "if":
            return node
        _, op, (cmp, l, r), yes, no = node
        if cmp == "CMPB" and l[0] != "imm" and r[0] != "imm":
            same = bool(bits & 1 << checks.index(tuple(sorted((l, r)))))
            condition = same if op in EQUAL else not same
        else:
            # A register needle cannot be silently treated as the current byte.
            require(all(x[0] in {"imm", "byte"} for x in (l, r)))
            lv, rv = [x[1] & 255 if x[0] == "imm" else byte for x in (l, r)]
            if cmp == "TESTB":
                lv, rv = lv & rv, 0
            if op in EQUAL:
                condition = lv == rv
            elif op in UNEQUAL:
                condition = lv != rv
            elif op in BELOW:
                condition = lv < rv
            elif op in AT_LEAST:
                condition = lv >= rv
            elif op in {"JA", "JHI"}:
                condition = lv > rv
            else:
                condition = lv <= rv
        return evaluate(yes if condition else no, byte, bits)

    cont = ("next",)
    index = ("return", ("cursor",))
    absent = ("return", ("imm", -1))
    true = ("return", ("imm", 1))
    false = ("return", ("imm", 0))
    if len(bases) == 2:
        # Other byte/constant comparisons on the second stream would need two
        # independent 8-bit domains. This proof handles byte equality only.
        def pure_equality(node):
            if node[0] != "if":
                return True
            return (
                node[2][0] == "CMPB"
                and all(x[0] == "byte" for x in node[2][1:])
                and all(pure_equality(x) for x in node[3:])
            )

        require(
            pure_equality(tree)
            and len(checks) == 1
            and eof in {index, ("return", ("length", limit))}
            and output[0] == "MOVQ"
        )
        require(evaluate(tree, 0, 0) == index and evaluate(tree, 0, 1) == cont)
        family = "bounded-first-difference"
        requirements = ["both-readable-for-n"]
    elif checks:
        require(
            all({l[0], r[0]} == {"needle", "byte"} for l, r in checks)
            and eof == absent
            and output[0] == "MOVQ"
        )
        require(
            all(
                evaluate(tree, byte, mask) == (index if mask else cont)
                for mask in range(1 << len(checks))
                for byte in range(256)
            )
        )
        family = "byte-find-any2" if len(checks) == 2 else "bytes-index-byte"
        requirements = []
    else:
        require(output[0] == "MOVB" and eof == true)
        truth = [evaluate(tree, byte, 0) for byte in range(256)]
        if all(x == (cont if i < 128 else false) for i, x in enumerate(truth)):
            family = "ascii-valid"
        elif all(x == (cont if 32 <= i < 127 else false) for i, x in enumerate(truth)):
            family = "ascii-printable"
        else:
            raise UnknownShape
        requirements = []
    return {
        "family": family,
        "scope": "function",
        "blocks": [b["id"] for b in blocks],
        "requirements": requirements,
        "facts": {"bounds_source": limit, "return_slot": output[1], "permits_empty": True},
    }


def byte_scan_full(fn, blocks):
    if len(blocks) < 4:
        return
    try:
        return parse_scan(fn, blocks)
    except UnknownShape:
        return
