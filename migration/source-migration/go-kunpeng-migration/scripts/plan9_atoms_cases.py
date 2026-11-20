"""Reproducible positive, near-miss and evidence fixtures for concrete atomic forms."""

# Each replacement changes one operand while retaining the mnemonic and operand count.
# Other concrete forms may accept the resulting instruction. Only the selected ID must reject it.
ALTERNATIVES = {
    "g": ("AL", "low byte instead of a whole general register"),
    "b": ("AH", "legacy high byte instead of a low byte"),
    "hi": ("AL", "low byte instead of a legacy high byte"),
    "cl": ("DL", "shift count comes from a different byte register"),
    "countcx": ("DX", "count comes from a different general register"),
    "colon": ("AX", "single register in place of the ordered register pair"),
    "x": ("Y1", "256-bit instead of 128-bit operand"),
    "y": ("X1", "128-bit instead of 256-bit operand"),
    "z": ("Y1", "256-bit instead of 512-bit operand"),
    "ex": ("Y1", "256-bit instead of 128-bit EVEX operand"),
    "ey": ("X1", "128-bit instead of 256-bit EVEX operand"),
    "ez": ("Y1", "256-bit instead of 512-bit EVEX operand"),
    "x0": ("X1", "different implicit blend-mask register"),
    "k": ("K8", "mask register outside the architectural register file"),
    "kx": ("K0", "unmasked encoding instead of an active predicate"),
    "mem": ("16(SI)(DI*4)", "indexed address instead of base plus displacement"),
    "idx": ("16(SI)", "removed the scaled index"),
    "ptr": ("1(SI)", "nonzero displacement on a zero-displacement address"),
    "vsibx": ("(SI)(Y3*2)", "256-bit instead of 128-bit vector index"),
    "vsiby": ("(SI)(X3*2)", "128-bit instead of 256-bit vector index"),
    "vsibz": ("(SI)(Y3*2)", "256-bit instead of 512-bit vector index"),
    "label": ("2(PC)", "relative instruction displacement instead of a named local target"),
    "pc": ("test_target", "named label instead of a relative instruction displacement"),
    "imm": ("AX", "runtime register instead of a compile-time literal"),
    "imm16": ("$65536", "first unsigned value beyond sixteen bits"),
    "imm32": ("$2147483648", "first positive value beyond signed imm32"),
    "in16": ("$16", "shift reaches the operand width"),
    "in32": ("$32", "shift reaches the operand width"),
    "in64": ("$64", "shift reaches the operand width"),
    "u8": ("$256", "immediate exceeds one byte"),
    "over64": ("$63", "last count below the large-count interval"),
    "zero": ("$1", "nonzero operation instead of an identity"),
    "one": ("$2", "count exceeds the singleton form"),
    "parimm": ("$8", "first excluded parity immediate"),
    "nibble": ("$16", "selector exceeds four bits"),
    "roundimm": ("$4", "requests dynamic rounding-mode selection"),
    "scaleimm": ("$12", "sets the rounding-control bit excluded by this scale rule"),
    "reduceimm": ("$9", "changes the reduction rounding mode"),
    "strimm": ("$1", "requests a different string comparison element type"),
}


def evidence_negative(ident, keys):
    # Hold every other obligation fixed. Removing only the actual contract detects
    # accidental weakening that a check with an entirely empty proof would miss.
    key = next(
        (k for k in keys if k not in ("temp_available", "asimd_available") and not k.startswith("corpus:")),
        keys[0],
    )
    return {"id": ident + ".reject.evidence." + key, "withhold": key, "expect": "missing-source-evidence"}


def instruction_cases(form, args, required):
    def change(suffix, operands, reason, op=form.op):
        return {"id": form.id + ".reject." + suffix, "op": op, "args": operands, "reason": reason}

    negative = []
    for left, right in form.distinct:
        a, b = ord(left) - ord("a"), ord(right) - ord("a")
        changed = list(args)
        changed[b] = changed[a]
        negative.append(change("alias-" + left + right, changed, "aliased operands required to be distinct"))
    if form.op.startswith(("VPGATHER", "VGATHER")):
        # VEX gather forbids any shared register number between destination, mask and VSIB index.
        index = next(i for i, kind in enumerate(form.args) if kind.startswith("vsib"))
        vector = next(i for i, kind in enumerate(form.args) if kind in ("x", "y", "ex", "ey", "z", "ez"))
        changed = list(args)
        changed[index] = "(SI)(" + form.args[index][-1].upper() + args[vector][1:] + "*2)"
        negative.append(
            change("gather-index-alias", changed, "uses the data register number as the VSIB index")
        )
    for index, kind in enumerate(form.args):
        other, reason = ALTERNATIVES[kind]
        changed = list(args)
        changed[index] = other
        negative.append(change("operand-" + str(index + 1), changed, reason))
    if not args:
        sibling = {
            "STD": "CLD",
            "CLD": "STD",
            "STC": "CLC",
            "CLC": "STC",
            "VZEROUPPER": "VZEROALL",
            "VZEROALL": "VZEROUPPER",
        }
        negative.append(
            change(
                "opcode",
                [],
                "different zero-operand operation",
                sibling.get(form.op, "PAUSE" if form.op == "NOP" else "NOP"),
            )
        )
    return {
        "positive": {"id": form.id + ".accept", "op": form.op, "args": args, "evidence_keys": required},
        "source_negatives": negative,
        "evidence_negative": evidence_negative(form.id, required),
    }


def sequence_cases(seq, source, required):
    negative = []

    def mutate(suffix, index, arg_index, value, reason):
        other = [{"op": item["op"], "args": list(item["args"])} for item in source]
        if arg_index is None:
            other[index]["op"] = value
        else:
            other[index]["args"][arg_index] = value
        negative.append({"id": seq.id + ".reject." + suffix, "source": other, "reason": reason})

    seen = set()
    for i, (_, pattern) in enumerate(seq.steps):
        for j, field in enumerate(pattern.split()):
            if ":" not in field:
                old = int(source[i]["args"][j][1:])
                mutate(f"literal-{i}-{j}", i, j, "$" + str(old + 1), "adjacent literal changes the algorithm")
            else:
                name, kind = field.split(":")
                if name in seen and kind in ("x", "g"):
                    mutate(
                        f"flow-{i}-{j}",
                        i,
                        j,
                        "X15" if kind == "x" else "R15",
                        "consumer reads a different register from the producer",
                    )
                seen.add(name)
    if source[0]["op"] in ("REP", "REPN"):
        other = "REP" if source[0]["op"] == "REPN" else "REPN"
        mutate("prefix", 0, None, other, "repeat prefix has different termination semantics")
    elif len(source) > 1:
        branch = {"JGT": "JGE", "JCS": "JCC", "JLS": "JHI", "JEQ": "JNE", "JNE": "JEQ"}
        for i, item in enumerate(source):
            if item["op"] in branch:
                mutate("condition", i, None, branch[item["op"]], "branch tests a different relation")
                break
    if not negative:
        raise ValueError("no semantic negative defined for sequence " + seq.id)
    return {
        "positive": {"id": seq.id + ".accept", "source": source, "evidence_keys": required},
        "source_negatives": negative,
        "evidence_negative": evidence_negative(seq.id, required),
    }
