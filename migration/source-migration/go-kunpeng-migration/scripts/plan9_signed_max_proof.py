"""Recognize a bounded signed int32 maximum on an amd64 scalar path."""

from plan9_block_facts import GPR, operand


PATTERN = "bounded-signed-i32-maximum"
EQUAL_BRANCH = {"JE", "JEQ", "JZ"}
UNEQUAL_BRANCH = {"JNE", "JNZ"}


def args(item):
    return tuple("".join(value.split()) for value in item["args"])


def address(text, base, index=None, scale=1, displacement=0, *, symbolic=False):
    parsed = operand(text).get("address")
    return (parsed is not None and (parsed["base"], parsed["index"], parsed["scale"], parsed["displacement"])
            == (base, index, scale, displacement) and bool(parsed["symbol"]) == symbolic)


def exact_ops(items, *opcodes):
    return tuple(item["op"] for item in items) == opcodes


def loop_registers(block):
    items = block["instructions"]
    if len(items) != 6:
        return None
    load, compare, update, advance, bound, branch = items
    if (load["op"] not in ("MOVLQZX", "MOVL") or compare["op"] != "CMPL"
            or update["op"] not in ("CMOVLGT", "CMOVLGE") or advance["op"] != "INCQ"
            or bound["op"] != "CMPQ" or branch["op"] not in UNEQUAL_BRANCH):
        return None
    if tuple(len(args(item)) for item in items) != (2, 2, 2, 1, 2, 1):
        return None
    memory, value = args(load)
    lhs, maximum = args(compare)
    cursor, limit = args(bound)
    base = operand(memory).get("address", {}).get("base")
    registers = (base, limit, maximum, cursor, value)
    if (len(set(registers)) != len(registers) or not all(reg and reg != "SP" and GPR.fullmatch(reg) for reg in registers)
            or lhs != value or args(update) != (value, maximum) or args(advance) != (cursor,)
            or not address(memory, base, cursor, 4)):
        return None
    return registers


def discover_signed_max_regions(function):
    if function["goarch"] != "amd64":
        return []
    result = []
    for block in function["blocks"]:
        if loop_registers(block) is None:
            continue
        identifier = block["id"]
        items = block["instructions"]
        result.append({"pattern": PATTERN,
                       "regions": [{"role": "scalar-signed-max-loop", "blocks": [identifier],
                                    "start_line": items[0]["line"], "end_line": items[-1]["line"]}],
                       "evidence": [{"block": identifier, "line": item["line"], "op": item["op"]} for item in items]})
    return result


def successors(function, identifier, kinds):
    edges = [edge for edge in function["edges"] if edge["from"] == identifier]
    if (sorted(edge["kind"] for edge in edges) != sorted(kinds)
            or any(edge.get("unresolved_reason") for edge in edges)):
        return {}
    return {edge["kind"]: edge["to"] for edge in edges}


def entry_reads(items, base, limit, maximum):
    if (len(items) != 5 or not exact_ops(items[:4], "MOVQ", "MOVQ", "XORQ", "CMPQ")
            or items[4]["op"] not in EQUAL_BRANCH or len(args(items[4])) != 1):
        return False
    if any(len(args(item)) != 2 for item in items[:4]):
        return False
    base_slot, base_register = args(items[0])
    len_slot, len_register = args(items[1])
    if not (address(base_slot, "FP", symbolic=True) and address(len_slot, "FP", displacement=8, symbolic=True)):
        return False
    base_symbol = operand(base_slot)["address"]["symbol"]
    length_symbol = operand(len_slot)["address"]["symbol"]
    zero = operand(args(items[3])[1]).get("value")
    return (base_symbol.endswith("_base") and length_symbol == base_symbol[:-5] + "_len"
            and (base_register, len_register) == (base, limit) and args(items[2]) == (maximum, maximum)
            and args(items[3])[0] == limit and zero == 0)


def seeded_path(function, items, start, loop, base, maximum, cursor):
    if len(items) not in (2, 4) or not exact_ops(items[:2], "XORQ", "MOVLQZX"):
        return False
    if (args(items[0]) != (cursor, cursor) or len(args(items[1])) != 2
            or args(items[1])[1] != maximum or not address(args(items[1])[0], base)):
        return False
    if len(items) == 2:
        return successors(function, start, ("next",)).get("next") == loop
    compare, branch = items[2:]
    cmp_args = args(compare)
    edges = successors(function, start, ("taken", "fallthrough"))
    return (compare["op"] == "CMPB" and len(cmp_args) == 2 and address(cmp_args[0], "SB", symbolic=True)
            and operand(cmp_args[1]).get("value") == 0 and branch["op"] in EQUAL_BRANCH | UNEQUAL_BRANCH
            and len(args(branch)) == 1
            and loop in edges.values() and len(set(edges.values())) == 2)


def exit_writes(items, maximum):
    return (exact_ops(items, "MOVL", "RET") and len(args(items[0])) == 2 and args(items[0])[0] == maximum
            and address(args(items[0])[1], "FP", displacement=24, symbolic=True) and not args(items[1]))


def prove_signed_max(function, proposal):
    """Prove the scalar path only, including the empty guard and ABI-shaped result."""
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none", "unresolved": [], "host_blockers": []}
    if proposal["pattern"] != PATTERN or function["goarch"] != "amd64":
        return result
    blocks = {block["id"]: block for block in function["blocks"]}
    loop = proposal["regions"][0]["blocks"][0]
    registers = loop_registers(blocks[loop])
    if registers is None:
        return result
    base, limit, maximum, cursor, _ = registers
    entry = function["entry"]
    entry_edges = successors(function, entry, ("taken", "fallthrough"))
    loop_edges = successors(function, loop, ("taken", "fallthrough"))
    done = entry_edges.get("taken")
    start = entry_edges.get("fallthrough")
    if (done not in blocks or start not in blocks or len({entry, done, start, loop}) != 4
            or loop_edges.get("taken") != loop or loop_edges.get("fallthrough") != done
            or not entry_reads(blocks[entry]["instructions"], base, limit, maximum)
            or not seeded_path(function, blocks[start]["instructions"], start, loop, base, maximum, cursor)
            or not exit_writes(blocks[done]["instructions"], maximum)
            or not successors(function, done, ("return",))):
        result["unresolved"].append({"code": "signed-max-path", "detail": "Could not prove the empty guard, first-element seed, unit-stride scalar path and int32 exit."})
        return result
    evidence = [{"block": identifier, "line": item["line"], "op": item["op"]}
                for identifier in (entry, start, loop, done) for item in blocks[identifier]["instructions"]]
    explanation = (f"Entry {entry} reads the ABI-shaped slice pointer and length and returns zero on empty input. "
                   f"Block {start} seeds from data[0]. Loop {loop} applies a signed 32-bit maximum on adjacent "
                   f"elements with a unit index until length. Only the low 32-bit scalar result is stored at {done}.")
    facts = {"operation": "signed-max", "element_bits": 32, "element_type": "signed", "access": "contiguous",
             "bounds": "bounded", "effects": "read-only", "result": "signed-maximum-or-zero",
             "dependency": "associative-reduction", "permits_empty": True}
    result.update(proved_scope="loop", evidence=evidence,
                  semantic_facts={key: {"value": value, "evidence": explanation} for key, value in facts.items()},
                  host_blockers=[
                      {"code": "source-alternate-paths", "detail": "Any alternate vector and feature paths are outside the proved scalar path."},
                      {"code": "host-abi-and-dispatch", "detail": "Confirm the Go declaration and slice contract before replacing the host. Preserve host build constraints, ABI and feature dispatch."},
                  ])
    return result
