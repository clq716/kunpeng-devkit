"""Prove a bounded AVX2 printable-ASCII chunk from its lane predicates."""

import re

from plan9_block_facts import GPR, operand
from plan9_region_discovery import VECTOR_REGISTER, evidence, operands, region
from plan9_region_scope import known_successor


PATTERN = "bounded-printable-ascii"
OPCODES = ("VMOVDQU", "VPCMPGTB", "VPCMPGTB", "VPANDN", "ADDQ", "SUBQ", "VPMOVMSKB", "XORL")


def immediate(arg, number):
    return operand(arg).get("value") == number


def chunk(block):
    instructions = block["instructions"]
    if (len(instructions) != 9 or tuple(ins["op"] for ins in instructions[:-1]) != OPCODES
            or instructions[-1]["op"] not in {"JNE", "JNZ"}):
        return None
    load, gt_lower, gt_upper, combine, advance, decrement, mask, invert, _ = map(operands, instructions)
    if tuple(map(len, (load, gt_lower, gt_upper, combine, advance, decrement, mask, invert))) != (2, 3, 3, 3, 2, 2, 2, 2):
        return None
    data, vector = load
    lower, left, lower_mask = gt_lower
    upper, right, upper_mask = gt_upper
    valid_mask = combine[2]
    if (not all(reg.startswith("Y") and VECTOR_REGISTER.fullmatch(reg)
                for reg in (vector, lower, upper, lower_mask, upper_mask, valid_mask))
            or left != vector or right != vector or vector in (lower, upper, lower_mask)
            or lower == upper or {lower_mask, upper_mask, valid_mask} & {lower, upper}
            or lower_mask == upper_mask or combine[:2] != (lower_mask, upper_mask)):
        return None
    address = operand(data)
    base, count = advance[1], decrement[1]
    bits = mask[1]
    if (address.get("kind") != "mem" or data != f"({base})"
            or base == count or any(reg == "SP" or not GPR.fullmatch(reg) for reg in (base, count, bits))
            or bits in (base, count) or not immediate(advance[0], 32) or not immediate(decrement[0], 32)
            or mask[0] != valid_mask or invert[1] != bits or not immediate(invert[0], 0xFFFFFFFF)):
        return None
    return lower, upper, count


def discover_printable_regions(function):
    for block in function["blocks"]:
        if chunk(block):
            items = [(block["id"], ins) for ins in block["instructions"]]
            yield {"pattern": PATTERN, "regions": [region("predicate-chunk", items)],
                   "evidence": evidence(items),
                   "unresolved": ["Check the bound, threshold definitions and failing branch."]}


def reaches_without(graph, goal, required):
    successors = {}
    for edge in graph["edges"]:
        if target := known_successor(edge):
            successors.setdefault(edge["from"], []).append(target)
    pending = [graph["entry"]]
    visited = {required}
    while pending:
        point = pending.pop()
        if point in visited:
            continue
        if point == goal:
            return True
        visited.add(point)
        pending.extend(successors.get(point, ()))
    return False


def threshold(graph, compare, register, value):
    number = register[1:]
    seed = "X" + number
    aliases = {seed, register, "Z" + number}
    definition = []
    references = []
    for block in graph["blocks"]:
        instructions = block["instructions"]
        for pos, ins in enumerate(instructions):
            args = operands(ins)
            if ins["op"] in {"CALL", "VZEROALL", "VZEROUPPER", "WORD", "DWORD", "BYTE"}:
                return []
            if not aliases.intersection(args):
                continue
            if (ins["op"] == "VPCMPGTB" and len(args) == 3 and args[0] in aliases
                    and args[1] not in aliases and args[2] not in aliases):
                continue
            references.append(ins)
            if ins["op"] != "VPBROADCASTB" or args != (seed, register) or pos < 2:
                continue
            move, insert = instructions[pos - 2:pos]
            source, load = operands(move), operands(insert)
            if (move["op"] == "MOVB" and len(source) == 2 and immediate(source[0], value)
                    and insert["op"] == "PINSRB" and len(load) == 3 and immediate(load[0], 0)
                    and operand(source[1]).get("width") == 8 and operand(source[1]).get("offset") == 0
                    and operand(source[1])["name"] == load[1] and load[2] == seed
                    and not reaches_without(graph, compare["id"], block["id"])):
                definition = [(block["id"], item) for item in (move, insert, ins)]
    return definition if definition and references == [item for _, item in definition[1:]] else []


def guard_and_failure(graph, blocks, compare, count):
    block_id = compare["id"]
    incoming = [edge for edge in graph["edges"] if known_successor(edge) == block_id]
    taken = [edge for edge in graph["edges"] if edge["from"] == block_id and edge["kind"] == "taken"]
    if (block_id == graph["entry"] or len(incoming) != 1 or incoming[0]["kind"] != "fallthrough"
            or len(taken) != 1 or not known_successor(taken[0])):
        return []
    guard, fail = blocks[incoming[0]["from"]], blocks[taken[0]["to"]]
    if len(guard["instructions"]) != 2 or len(fail["instructions"]) != 2:
        return []
    cmp_ins, skip = guard["instructions"]
    ret, exit_ins = fail["instructions"]
    cmp_args, result = operands(cmp_ins), operands(ret)
    if (cmp_ins["op"] != "CMPQ" or len(cmp_args) != 2 or cmp_args[0] != count or not immediate(cmp_args[1], 32)
            or skip["op"] not in {"JB", "JC", "JNAE"} or ret["op"] not in {"SETEQ", "SETZ"}
            or len(result) != 1 or operand(result[0]).get("address", {}).get("base") != "FP"
            or exit_ins["op"] != "RET"):
        return []
    return [(guard["id"], cmp_ins), (guard["id"], skip), (fail["id"], ret)]


def prove_printable(graph, proposal):
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none", "unresolved": [], "host_blockers": []}
    blocks = {block["id"]: block for block in graph["blocks"]}
    compare = blocks[proposal["regions"][0]["blocks"][0]]
    checked = chunk(compare)
    if not checked or graph.get("gaps"):
        result["unresolved"] = [{"code": "unknown-printable-path", "detail": "Unproved predicates or CFG edges."}]
        return result
    lower, upper, count = checked
    lower_setup, upper_setup = threshold(graph, compare, lower, 31), threshold(graph, compare, upper, 126)
    guard = guard_and_failure(graph, blocks, compare, count)
    if not lower_setup or not upper_setup or not guard:
        result["unresolved"] = [{"code": "unproved-printable-range", "detail": "Threshold broadcasts, bound or failure result could not be proved."}]
        return result
    locations = lower_setup + upper_setup + guard + [(compare["id"], ins) for ins in compare["instructions"]]
    source = ", ".join(f"{block}:{item['line']}" for block, item in locations)
    facts = {"operation": "ascii-printable", "element_bits": 8, "bounds": "contiguous-count",
             "predicate": "printable-ascii-0x20-through-0x7e", "output": "all-elements-pass",
             "effects": "read-only", "timing": "early-exit-permitted", "chunk_bytes": 32}
    result.update(proved_scope="chunk", evidence=evidence(locations),
                  semantic_facts={key: {"value": value, "evidence": source} for key, value in facts.items()},
                  host_blockers=[{"code": "printable-host-binding",
                                  "detail": "Check actual readable range, host dispatch, tail, Boolean ABI slot, and continuation state."}])
    return result
