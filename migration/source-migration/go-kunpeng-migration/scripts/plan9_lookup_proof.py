"""Derive local indexed-read facts without assuming a replacement writer."""

import re

from plan9_block_facts import GPR, number, operand
from plan9_region_discovery import VECTOR_MOVES, VECTOR_REGISTER, operands


LANES = {"X": 4, "Y": 8, "Z": 16}
WORD_MASK = (1 << 32) - 1
VSIB = re.compile(r"([^()]*)\(([^()]+)\)\(([XYZ]\d+)\*4\)")
OPMASK = re.compile(r"K[1-7]\Z")
MASK_WRITES = {"KANDQ", "KMOVQ", "KNOTQ", "KORQ", "KSHIFTLQ", "KXORQ"}
VEC_WRITES = VECTOR_MOVES | {
    "VPAND", "VPANDD", "VPANDQ", "VPBROADCASTD", "VPCMPEQD", "VPCMPEQQ",
    "VPGATHERDD", "VPMOVZXBD", "VPSRLD",
}


def parse_gather(item):
    """Check the two Plan 9 source orders and one ordinary u32 table stride."""
    args = operands(item)
    if item["op"] != "VPGATHERDD" or len(args) != 3:
        return None
    first, second, dst = args
    if not VECTOR_REGISTER.fullmatch(dst):
        return None
    evex = OPMASK.fullmatch(second) is not None
    memory, mask = (first, second) if evex else (second, first)
    address = VSIB.fullmatch(memory)
    if not address:
        return None
    displacement, base, index = address.groups()
    offset = number(displacement) if displacement else 0
    if (offset is None or not -(1 << 31) <= offset < 1 << 31
            or not GPR.fullmatch(base) or not VECTOR_REGISTER.fullmatch(index)
            or index[0] != dst[0] or index == dst):
        return None
    if not evex and (dst[0] == "Z" or not VECTOR_REGISTER.fullmatch(mask)
                     or mask[0] != dst[0] or mask in (index, dst)
                     or any(int(reg[1:]) >= 16 for reg in (mask, index, dst))):
        return None
    return {"base": base, "displacement": offset, "scale": 4, "index": index,
            "mask": mask, "destination": dst, "lanes": LANES[dst[0]], "index_lane_bits": 32}


def last_vector_write(instructions, before, register):
    """Search only the current block and stop at an unknown effect."""
    for position in range(before - 1, -1, -1):
        item = instructions[position]
        args = operands(item)
        opcode = item["op"].partition(".")[0]
        if opcode in MASK_WRITES:
            continue
        if opcode not in VEC_WRITES or not args:
            break
        if opcode == "VPGATHERDD":
            gather = parse_gather(item)
            if gather is None:
                break
            # The VEX gather also updates its vector mask.
            written = (gather["destination"], gather["mask"])
        elif VECTOR_REGISTER.fullmatch(args[-1]):
            written = (args[-1],)
        else:
            break
        for target in written:
            if VECTOR_REGISTER.fullmatch(target) and target[1:] == register[1:]:
                return position, item, args if target == register and target == args[-1] else ()
    return None


def vector_or_memory(value, width):
    return ((VECTOR_REGISTER.fullmatch(value) is not None and value[0] == width)
            or operand(value)["kind"] == "mem")


def byte_extension(op, args):
    if ((op == "VPMOVZXBD" and len(args) == 2
         or op == "VPMOVZXBD.Z" and len(args) == 3 and OPMASK.fullmatch(args[1]))
            and vector_or_memory(args[0], "X")):
        return args[0]
    return None


def byte_source(instructions, before, register):
    """Recognize ordered byte lanes, either loaded directly or from a full byte vector load."""
    definition = last_vector_write(instructions, before, register)
    if definition is None:
        return None
    position, item, args = definition
    source = byte_extension(item["op"], args)
    if source is None:
        return None
    load = item
    if VECTOR_REGISTER.fullmatch(source):
        vector_load = last_vector_write(instructions, position, source)
        if vector_load is None:
            return None
        _, load, load_args = vector_load
        if load["op"] not in VECTOR_MOVES or len(load_args) != 2:
            return None
        source = load_args[0]
    address = operand(source)
    if address["kind"] != "mem" or not address["address"]["base"] or address["address"]["symbol"]:
        return None
    return {"address": source, "load_line": load["line"], "zero_extend_line": item["line"],
            "lane_bytes": LANES[register[0]]}


def index_bound(instructions, before, register, depth=12):
    """Prove an upper bound for every u32 lane; stop at unsupported definitions."""
    if depth <= 0:
        return None
    definition = last_vector_write(instructions, before, register)
    if definition is None:
        return None
    position, item, args = definition
    op = item["op"]
    if byte_extension(op, args) is not None:
        return 255, [item["line"]]
    if (op == "VPSRLD" and len(args) == 3 and vector_or_memory(args[1], register[0])
            and args[0].startswith("$")):
        shift = number(args[0][1:])
        if shift is not None and 0 < shift < 256:
            return WORD_MASK >> shift, [item["line"]]
    if (op in {"VPAND", "VPANDD", "VPANDQ"} and len(args) == 3
            and all(vector_or_memory(src, register[0]) for src in args[:2])
            and any(VECTOR_REGISTER.fullmatch(src) for src in args[:2])):
        known = [index_bound(instructions, position, src, depth - 1) for src in args[:2]
                 if VECTOR_REGISTER.fullmatch(src)]
        available = [bound for bound in known if bound is not None]
        if available:
            upper, lines = min(available, key=lambda bound: bound[0])
            return upper, [*lines, item["line"]]
    return None


def blocker(code, detail):
    return {"code": code, "detail": detail}


def prove_lookup(graph, proposal):
    """Prove only the gather chunk identified in a discovery proposal."""
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none", "unresolved": [],
              "host_blockers": []}
    if proposal["pattern"] != "indexed-lookup-and-ordered-writer" or graph["goarch"] != "amd64":
        return result

    blocks = {block["id"]: block for block in graph["blocks"]}
    lookups = [region for region in proposal["regions"] if region["role"] == "indexed-lookup"]
    evidence = result["evidence"]
    unresolved = result["unresolved"]
    for region in lookups:
        for block in region["blocks"]:
            items = blocks[block]["instructions"]
            for position, item in enumerate(items):
                line = item["line"]
                if not region["start_line"] <= line <= region["end_line"]:
                    continue
                if not item["op"].startswith(("VPGATHER", "VGATHER")):
                    continue
                gather = parse_gather(item)
                if gather is None:
                    unresolved.append(blocker("unsupported-gather", f"Line {line} is outside the checked u32 gather forms."))
                    continue
                row = {"block": block, "line": line, "op": item["op"], "gather": gather}
                bound = index_bound(items, position, gather["index"])
                if bound is not None:
                    upper, definitions = bound
                    row["index_maximum"] = upper
                    row["index_definition_lines"] = definitions
                source = byte_source(items, position, gather["index"])
                if source is not None:
                    row["byte_source"] = source
                evidence.append(row)

    if not evidence or unresolved:
        if not evidence:
            unresolved.append(blocker("no-proved-gather", "No source gather was proved in the proposed lookup region."))
        return result

    locations = ", ".join(str(row["line"]) for row in evidence)
    description = f"VPGATHERDD at source lines {locations} reads masked 32-bit lanes at base + displacement + signed index * 4."
    result["proved_scope"] = "chunk"
    result["semantic_facts"] = {key: {"value": value, "evidence": description}
                                for key, value in (("operation", "indexed-lookup"),
                                                   ("element_bits", 32), ("index_bits", 32))}
    if all("byte_source" in row for row in evidence):
        byte_lines = ", ".join(str(row["byte_source"]["zero_extend_line"]) for row in evidence)
        byte_description = f"Contiguous byte input is widened in lane order on lines {byte_lines} before the 32-bit VSIB gather."
        result["semantic_facts"].update({"operation": {"value": "u8-indexed-lookup", "evidence": byte_description},
                                         "index_bits": {"value": 8, "evidence": byte_description}})
    if all(row.get("index_maximum", WORD_MASK) < 1 << 31 for row in evidence):
        result["semantic_facts"]["index_type"] = {
            "value": "unsigned",
            "evidence": f"The local definitions at the gathers on lines {locations} clear each index sign bit, so unsigned addressing is equivalent.",
        }
    else:
        unresolved.append(blocker("signed-index-range", "The source sign-extends its u32 lane bits. Prove the sign bit clear before using unsigned indices."))

    result["host_blockers"] = [
        blocker("table-bounds", "The base register and scale do not prove the table, its ordinary-readable extent, or active index bounds."),
        blocker("mask-contract", "Preserve active lanes, inactive destinations and observable mask updates; the local opcode proof establishes no mask liveness."),
        blocker("scratch-and-alias", "Source gather writes registers. Physical ordered scratch and its length and non-overlap with inputs need a separate proof."),
        blocker("ordered-writer", "Packing, carried bit state, output capacity and tail exits are outside the proved gather chunk."),
    ]
    return result
