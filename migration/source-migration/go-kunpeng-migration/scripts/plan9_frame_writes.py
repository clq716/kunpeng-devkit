"""Check reachable ARM64 frame-relative stores against the compiler's saved LR/FP area."""

from collections import deque
import re

from plan9_workspace import WorkspaceError

ROW = re.compile(r"\s*\S+:(\d+)\s+(0x[0-9a-fA-F]+)\s+([0-9a-fA-F]{8})\s+(.+?)\s*$")
REG = re.compile(r"(?:R(?:[0-9]+|SP)|ZR)$", re.I)
MEM = re.compile(
    r"(-?(?:0x[0-9a-f]+|[0-9]+))?\((R(?:SP|[0-9]+))\)(?:\((R[0-9]+)(?:<<([0-3]))?\))?$",
    re.I,
)
ARM_MEM = re.compile(
    r"\[(sp|x[0-9]+)(?:,\s*(?:(#[+-]?[\da-fx]+)|(x[0-9]+)(?:,\s*(lsl|uxtw|sxtw)(?:\s*#([0-3]))?)?))?\]",
    re.I,
)


def register(name):
    return "RSP" if name.lower() == "sp" else name.upper().replace("X", "R")


MAX_SIGNED = (1 << 63) - 1


def join(left, right, *, widen=False, guarded=None):
    # Retain a possible frame alias at a merge with unrelated, caller-owned data.
    result = {}
    for key in left.keys() | right.keys():
        a, b = value(key, left), value(key, right)
        if a == b:
            result[key] = a
        elif key == "@cmp":
            continue
        elif a and b and a[0] == b[0]:
            lo = None if a[1] is None or b[1] is None else min(a[1], b[1])
            hi = None if a[2] is None or b[2] is None else max(a[2], b[2])
            if widen:
                # Widen only on loop backedges. A just-proven upper bound on
                # that edge stays valid when the old header interval also fits.
                if a[1] is not None and lo is not None and lo < a[1]:
                    lo = None
                if a[2] is not None and hi is not None and hi > a[2] and key != guarded:
                    hi = None
            result[key] = (a[0], lo, hi)
        else:
            alias = next((v for v in (a, b) if v and v[0] == "sp"), None)
            if alias:
                result[key] = alias
    return result


def value(name, values):
    if name == "RSP":
        return values.get(name, ("sp", 0, 0))
    if name == "ZR":
        return ("int", 0, 0)
    if re.fullmatch(r"\$-?(?:0x[\da-fA-F]+|[0-9]+)", name):
        n = int(name[1:], 0)
        return ("int", n, n)
    return values.get(name)


def plus(left, right):
    if not left or not right:
        return (
            ("sp", None, None)
            if any(v and v[0] == "sp" for v in (left, right))
            else None
        )
    kind = "sp" if "sp" in (left[0], right[0]) else "int"
    if left[0] == right[0] == "sp":
        return ("sp", None, None)
    if None in left[1:] or None in right[1:]:
        return (kind, None, None)
    lo, hi = left[1] + right[1], left[2] + right[2]
    if lo < -(1 << 63) or hi > MAX_SIGNED:
        return (kind, None, None)
    return (kind, lo, hi)


def scaled(offset, shift, addend=0):
    if not offset or offset[0] != "int" or None in offset[1:] or not 0 <= shift < 64:
        return ("int", None, None)
    lo, hi = ((x << shift) + addend for x in offset[1:])
    if lo < -(1 << 63) or hi > MAX_SIGNED:
        return ("int", None, None)
    return ("int", lo, hi)


def comparison(word, op, args, values):
    # The decoded 64-bit SUBS/CMP updates NZCV. A result written back over an
    # operand changes its value before the following branch can constrain it.
    if word >> 31 != 1 or op not in {"SUBS", "CMP"} or len(args) < 2:
        return None
    bound = value(args[0], values)
    reg = args[1]
    if not REG.fullmatch(reg) or (len(args) > 2 and reg == args[-1]):
        return None
    if bound and bound[0] == "int" and bound[1] is not None and bound[1] == bound[2]:
        return (reg, bound[1], bound[2])


def constrained_edge(previous, word, taken, values):
    if not previous or word & 0xFF000010 != 0x54000000:
        return values, None
    reg, limit, _ = previous
    cond = (word & 15) ^ (0 if taken else 1)
    # AArch64 unsigned <= / < prove a non-negative bound when the RHS is
    # below INT64_MAX. Signed <= / < preserve the incoming lower bound.
    if cond not in (3, 9, 11, 13) or not 0 <= limit <= MAX_SIGNED:
        return values, None
    prior = value(reg, values)
    if prior and prior[0] != "int":
        return values, None
    lo = 0 if cond in (3, 9) else None
    hi = limit - (cond in (3, 11))
    if prior:
        if prior[1] is not None:
            lo = prior[1] if lo is None else max(lo, prior[1])
        if prior[2] is not None:
            hi = min(hi, prior[2])
    if lo is not None and lo > hi:
        return None, None
    return {**values, reg: ("int", lo, hi)}, reg


def displacement(base, index, shift, constant, values, extend=None):
    addr = value(register(base), values)
    if not (addr and addr[0] == "sp"):
        return None
    delta = value(register(index), values) if index else ("int", 0, 0)
    if not delta or delta[0] != "int":
        return ("sp", None, None)
    if extend in ("uxtw", "sxtw"):
        signed = extend == "sxtw"
        lower, upper = (-(1 << 31), (1 << 31) - 1) if signed else (0, (1 << 32) - 1)
        if None in delta[1:] or delta[1] < lower or delta[2] > upper:
            delta = ("int", lower, upper)
    return plus(addr, scaled(delta, shift, constant))


def successors(pc, word, instruction, addresses):
    def target(bits, field):
        signed = field - (1 << bits) if field & (1 << (bits - 1)) else field
        return pc + signed * 4

    if instruction.startswith(("RET", "JMP (", "BR (")):
        return ()
    if word & 0xFC000000 == 0x14000000:
        return (target(26, word & 0x3FFFFFF),)
    if word & 0xFF000010 == 0x54000000 or word & 0x7E000000 == 0x34000000:
        return (pc + 4, target(19, (word >> 5) & 0x7FFFF))
    if word & 0x7E000000 == 0x36000000:
        return (pc + 4, target(14, (word >> 5) & 0x3FFF))
    return (pc + 4,) if pc + 4 in addresses else ()


def frame_writes(mapping, *, sve_rows=None, disassembly="", head_line=None):
    """Use actual Go object PCs and instructions. WORD rows were verified by the locked assembler."""
    sections = [
        s for s in re.split(r"(?m)(?=^TEXT )", mapping) if s.startswith("TEXT ")
    ]
    if len(sections) > 1:
        # The linker may emit an ABI wrapper alongside the actual Plan 9 body.
        # Each assembly TEXT has its own entry PC and frame. Never let a return
        # in an earlier section make a later function appear unreachable.
        assembly = [
            s for s in sections if s.splitlines()[0].rstrip().lower().endswith(".s")
        ]
        if not assembly:
            raise WorkspaceError(
                "Missing linked assembly TEXT section for frame-store verification"
            )
        for section in assembly:
            frame_writes(
                section, sve_rows=sve_rows, disassembly=disassembly, head_line=head_line
            )
        return
    decoded = {
        int(m[1], 16): (int(m[2], 16), m[3].strip())
        for line in disassembly.splitlines()
        if (m := re.match(r"\s*([0-9a-f]+):\s*([0-9a-f]{8})\s+(.+)", line, re.I))
    }
    rows = {
        int(m[2], 16): (int(m[1]), int(m[3], 16), m[4])
        for line in mapping.splitlines()
        if (m := ROW.fullmatch(line))
    }
    if not rows:
        raise WorkspaceError(
            "Missing actual ARM64 instructions for frame-store verification"
        )
    head = head_line or rows[min(rows)][0]
    # Toolchain-generated prologue instructions share the TEXT source line; user
    # instructions have their own mapped lines. Start after the ABI frame exists.
    body = {pc: row for pc, row in rows.items() if row[0] != head}
    if not body:
        return
    start = min(body)
    initial = {}
    for _, row in sorted(rows.items()):
        if row[0] != head:
            continue
        # Use the actual compiler prologue to locate FP relative to the frame
        # after SP allocation, including the FP slot immediately below SP.
        if fp := re.fullmatch(r"(SUB|ADD) \$([0-9]+), RSP, R29", row[2]):
            offset = int(fp[2]) * (-1 if fp[1] == "SUB" else 1)
            initial["R29"] = ("sp", offset, offset)
        elif row[2] == "MOVD RSP, R29":
            initial["R29"] = ("sp", 0, 0)
    incoming = {start: initial}
    todo = deque([start])
    while todo:
        pc = todo.popleft()
        line, word, ins = body[pc]
        values = incoming[pc].copy()
        op, _, raw = ins.partition(" ")
        args = [v.strip() for v in raw.split(",")]
        dst = args[-1]
        old_comparison = values.pop("@cmp", None)
        next_comparison = comparison(word, op, args, values)
        addr = None
        writeback = None
        addr_text = ""
        expected_word, sve = (sve_rows or {}).get(line, (None, ""))
        if expected_word is not None and expected_word != word:
            raise WorkspaceError(
                f"Encoded vector instruction differs from the linked word at line {line}, PC {pc:#x}"
            )
        if pc in decoded and decoded[pc][0] == word:
            sve = decoded[pc][1]
        if sve and re.match(r"st(?:nt)?[1-4][bhdwq]\b|str\s+[zp][0-9]+\b", sve, re.I):
            arm = ARM_MEM.search(sve)
            if arm:
                addr = displacement(
                    arm[1],
                    arm[3],
                    int(arm[5] or 0),
                    int((arm[2] or "#0")[1:], 0),
                    values,
                    arm[4],
                )
            elif re.search(r"\[(?:sp|x[0-9]+)", sve, re.I):
                unknown = re.search(r"\[(sp|x[0-9]+)", sve, re.I)[1]
                val = value(register(unknown), values)
                if val and val[0] == "sp":
                    addr = ("sp", None, None)
            addr_text = sve
        elif len(args) > 1 and (
            op.startswith(("MOV", "FMOV", "ST", "VST", "FST")) or op.startswith("SWP")
        ):
            mem = MEM.search(dst)
            if mem:
                addr = displacement(
                    mem[2], mem[3], int(mem[4] or 0), int(mem[1] or "0", 0), values
                )
                if op.endswith((".P", ".W")) and addr:
                    writeback = (mem[2], addr)
                if op.endswith(".P"):
                    addr = value(mem[2], values)
                addr_text = ins
        if addr and (addr[1] is None or addr[1] < 8):
            raise WorkspaceError(
                f"Unsafe or unbounded ARM64 frame store at source line {line}, PC {pc:#x}: {addr_text}. "
                "The Go frame reserves its saved return PC at SP+0 and may save FP below SP. "
                "Use allocated local storage with a proven lower bound of at least SP+8."
            )
        if addr_text:
            # A copied stack pointer can survive via a spill and reload. Keep a
            # conservative alias for an escaped or indirectly addressed spill.
            pointers = [
                v
                for r in re.findall(r"\bR(?:SP|[0-9]+)\b", raw.rsplit(",", 1)[0])
                if (v := value(r, values)) and v[0] == "sp"
            ]
            cell = (
                "@" + str(addr[1])
                if addr and addr[1] is not None and addr[1] == addr[2]
                else "@*"
            )
            if pointers:
                values[cell] = pointers[0] if len(pointers) == 1 else ("sp", None, None)
            elif cell != "@*":
                values.pop(cell, None)
        if writeback:
            values[writeback[0]] = writeback[1]
        if (
            REG.fullmatch(dst)
            and dst != "ZR"
            and not (
                op.startswith(("CMP", "TST", "CB", "TB", "RET"))
                or word & 0xFF000010 == 0x54000000
            )
        ):
            operands = [value(v, values) for v in args[:-1]]
            result = None
            if op == "MOVD" and len(operands) == 1:
                result = operands[0]
                if load := MEM.fullmatch(args[0]):
                    source = displacement(
                        load[2],
                        load[3],
                        int(load[4] or 0),
                        int(load[1] or "0", 0),
                        values,
                    )
                    cell = (
                        "@" + str(source[1])
                        if source and source[1] is not None and source[1] == source[2]
                        else None
                    )
                    result = values.get(cell) or values.get("@*")
            elif op == "ORR" and len(operands) == 2 and args[1] == "ZR":
                result = operands[0]
            elif op == "LSL" and len(operands) == 2 and args[0].startswith("$"):
                result = scaled(operands[1], int(args[0][1:], 0))
            elif op in {"ADD", "SUB"} and operands:
                first = operands[0]
                if op == "SUB" and first and first[0] == "int":
                    first = (
                        "int",
                        None if first[2] is None else -first[2],
                        None if first[1] is None else -first[1],
                    )
                result = plus(
                    first, operands[1] if len(operands) > 1 else value(dst, values)
                )
            elif (
                op == "AND"
                and operands
                and operands[0]
                and operands[0][0] == "int"
                and operands[0][1] is not None
                and operands[0][1] >= 0
            ):
                result = ("int", 0, operands[0][1])
            elif op.startswith("MOVWU"):
                result = ("int", 0, 2**32 - 1)
            elif any(x and x[0] == "sp" for x in operands):
                result = ("sp", None, None)
            if dst == "RSP" and (not result or result[0] != "sp"):
                result = ("sp", None, None)
            if result:
                values[dst] = result
            else:
                values.pop(dst, None)
        if match := re.fullmatch(r"cnt[bhwd]\s+(x[0-9]+)", sve.strip(), re.I):
            values[register(match[1])] = ("int", 2, 256)
        if next_comparison:
            values["@cmp"] = next_comparison
        for dest in successors(pc, word, ins, body):
            if dest not in body:
                continue
            edge, guarded = constrained_edge(
                old_comparison, word, dest != pc + 4, values
            )
            if edge is None:
                continue
            merged = (
                join(incoming[dest], edge, widen=dest <= pc, guarded=guarded)
                if dest in incoming
                else edge
            )
            if dest not in incoming or incoming[dest] != merged:
                incoming[dest] = merged
                todo.append(dest)


def from_source(mapping, source, symbol):
    from plan9_resources import symbol_text

    begin, rows = symbol_text(source, symbol)
    markers = {}
    for line, row in enumerate(rows, begin):
        op, separator, mnemonic = row.partition("// SVE:")
        if not separator:
            continue
        literal = re.fullmatch(r"\s*WORD\s+\$(0x[\da-fA-F]{8})\s*", op)
        markers[line] = (int(literal[1], 16) if literal else None, mnemonic.strip())
    frame_writes(mapping, sve_rows=markers, head_line=begin)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("symbol")
    options = parser.parse_args()
    try:
        from_source(
            options.mapping.read_text(), options.source.read_text(), options.symbol
        )
    except (OSError, ValueError) as error:
        parser.exit(2, str(error) + "\n")
    print("ARM64 frame-store check passed for " + options.symbol)
