"""Recognize reverse dual-byte search chunks in ordinary amd64 Plan 9 CFGs."""

from plan9_block_facts import GPR, operand
from plan9_region_discovery import VECTOR_REGISTER, opcode, operands, region


PATTERN = "last-of-two-bytes"
AVX = ("VMOVDQU", "VPCMPEQB", "VPCMPEQB", "VPOR", "VPMOVMSKB", "BSRL")
SSE = ("MOVOU", "MOVOU", "PCMPEQB", "PCMPEQB", "POR", "PMOVMSKB", "BSRL")
SETUP_OPS = {"MOVD", "VPBROADCASTB", "PUNPCKLBW", "PSHUFL", "CMPQ", "LEAQ", "JLT", "JMP"}


def vector(value, width):
    return VECTOR_REGISTER.fullmatch(value) is not None and value[0] == width and int(value[1:]) < 16


def comparison_chain(items):
    """Recognize one complete compare-mask-highest-set-bit chain."""
    if not items or opcode(items[-1]) not in {"JNE", "JNZ"}:
        return None
    operations = tuple(opcode(item) for item in items[:-1])
    args = [operands(item) for item in items]
    if operations == AVX and list(map(len, args)) == [2, 3, 3, 3, 2, 2, 1]:
        load, first, second, combine, mask, high, _ = args
        load_register = load[1]
        if (first[1] != load_register or second[1] != load_register
                or first[2] == load_register or first[2] == second[2]
                or set(combine[:2]) != {first[2], second[2]}):
            return None
        needle1, needle2 = first[0], second[0]
        written = (load_register, first[2], second[2], combine[2])
        width = "Y"
    elif operations == SSE and list(map(len, args)) == [2, 2, 2, 2, 2, 2, 2, 1]:
        load, copy, first, second, combine, mask, high, _ = args
        load_register = load[1]
        if (copy[0] != load_register or copy[0] == copy[1] or first[1] != load_register
                or second[1] != copy[1] or combine != (copy[1], load_register)):
            return None
        needle1, needle2 = first[0], second[0]
        written = (load_register, copy[1])
        combine = (*combine, combine[1])
        width = "X"
    else:
        return None

    address = operand(load[0])
    if (address["kind"] != "mem" or not all(vector(reg, width) for reg in (*written, needle1, needle2))
            or needle1 == needle2 or needle1 in written or needle2 in written
            or mask[0] != combine[2] or high[0] != mask[1]
            or not all(GPR.fullmatch(reg) for reg in (mask[1], high[1]))):
        return None
    address = address["address"]
    cursor = address["base"]
    scalar_writes = {mask[1], high[1]}
    if (not cursor or not GPR.fullmatch(cursor) or cursor in scalar_writes
            or address["index"] or address["symbol"] or address["displacement"]):
        return None
    return {"cursor": cursor, "width": 16 if width == "X" else 32,
            "needles": (needle1, needle2), "scalar_writes": scalar_writes}


def dominating_setup(graph, start):
    """Walk a unique predecessor chain outside the loop back edge."""
    blocks = {block["id"]: block for block in graph["blocks"]}
    chain = []
    visited = set()
    while start in blocks and start not in visited:
        visited.add(start)
        chain.insert(0, [(start, item) for item in blocks[start]["instructions"]])
        predecessors = [edge["from"] for edge in graph["edges"]
                        if edge.get("to") == start and edge["kind"] != "call" and not edge.get("unresolved_reason")]
        if len(predecessors) != 1:
            break
        start = predecessors[0]
    return [entry for block in chain for entry in block]


def splat(setup, needle):
    """Validate end-to-end byte broadcast and check intervening writes."""
    width = needle[0]
    length = 2 if width == "Y" else 4
    for position in range(len(setup) - length, -1, -1):
        sequence = setup[position:position + length]
        items = [item for _, item in sequence]
        expected = ("MOVD", "VPBROADCASTB") if width == "Y" else ("MOVD", "PUNPCKLBW", "PUNPCKLBW", "PSHUFL")
        if tuple(map(opcode, items)) != expected:
            continue
        args = list(map(operands, items))
        move = args[0]
        if len(move) != 2 or not GPR.fullmatch(move[0]) or not vector(move[1], "X"):
            continue
        if width == "Y":
            expected_args = [(move[1], needle)]
        else:
            expected_args = [(needle, needle), (needle, needle), ("$0", needle, needle)]
        if args[1:] != expected_args or width == "X" and move[1] != needle:
            continue
        remaining = [item for _, item in setup[position + length:]]
        if any(opcode(item) not in SETUP_OPS for item in remaining):
            return None
        destinations = [operands(item)[-1] for item in remaining if operands(item)]
        if any(VECTOR_REGISTER.fullmatch(value) and value[1:] == needle[1:] for value in destinations):
            return None
        return sequence
    return None


def proof_chunks(graph):
    """Keep proved fixed-width chunks separate from the surrounding search."""
    blocks = {block["id"]: block for block in graph["blocks"]}
    for loop in graph["loop_hints"]:
        entries = loop.get("entries", ())
        back = loop["back_edges"]
        if len(loop["blocks"]) != 3 or len(entries) != 1 or len(back) != 1 or loop.get("gaps"):
            continue
        header, latch = loop["header"], back[0]["from"]
        body_ids = set(loop["blocks"]) - {header, latch}
        if len(body_ids) != 1:
            continue
        body_id, = body_ids
        body = blocks[body_id]["instructions"]
        match = comparison_chain(body)
        if not match:
            continue
        guard = blocks[header]["instructions"]
        if len(guard) != 2 or opcode(guard[0]) != "CMPQ" or opcode(guard[1]) != "JBE":
            continue
        comparison = operands(guard[0])
        if (len(comparison) != 2 or comparison[0] != match["cursor"] or not GPR.fullmatch(comparison[1])
                or comparison[1] == match["cursor"] or comparison[1] in match["scalar_writes"]):
            continue
        guard_edges = {edge["kind"]: edge.get("to") for edge in graph["edges"] if edge["from"] == header}
        if guard_edges.get("fallthrough") != body_id or guard_edges.get("taken") in (None, *loop["blocks"]):
            continue
        step = blocks[latch]["instructions"]
        if (len(step) != 2 or opcode(step[0]) != "SUBQ" or opcode(step[1]) != "JMP"
                or operands(step[0]) != (f"${match['width']}", match["cursor"])):
            continue
        body_edges = {edge["kind"]: edge.get("to") for edge in graph["edges"] if edge["from"] == body_id}
        if body_edges.get("fallthrough") != latch or body_edges.get("taken") in (None, *loop["blocks"]):
            continue
        setup = dominating_setup(graph, entries[0]["from"])
        first, second = (splat(setup, needle) for needle in match["needles"])
        if first and second:
            yield body_id, body, match["width"], first + second


def discover_last_byte_regions(graph):
    if graph["goarch"] != "amd64":
        return []
    return [{"pattern": PATTERN, "regions": [region("reverse-dual-byte-mask", [(block, item) for item in body])],
             "evidence": [{"block": block, "line": item["line"], "op": item["op"]} for item in body],
             "unresolved": ["Review ABI, full-slice bounds and short-input exits before integrating a helper."]}
            for block, body, _, _ in proof_chunks(graph)]


def prove_last_byte(graph, proposal):
    """Return isolated kernel facts for a single fully recognized reverse chunk."""
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none", "unresolved": [], "host_blockers": []}
    for block, body, width, setup in proof_chunks(graph):
        selected = region("reverse-dual-byte-mask", [(block, item) for item in body])
        if [selected] != proposal["regions"]:
            continue
        first, last = body[0]["line"], body[-1]["line"]
        description = (f"Lines {first}–{last} read one contiguous {width}-byte chunk, compare two proven splats, "
                       "and select its greatest matching byte with BSRL when the nonzero mask takes the branch. "
                       "The isolated helper maps its no-match edge to -1.")
        values = {"operation": "find-last-any", "element_bits": 8, "access": "contiguous", "bounds": "bounded",
                  "effects": "read-only", "predicate": "byte-equals-either-of-two-targets", "dependency": "early-exit",
                  "result": "last-match-or-minus-one"}
        result.update(proved_scope="chunk", semantic_facts={key: {"value": value, "evidence": description}
                                                          for key, value in values.items()},
                      evidence=[{"block": block, "line": item["line"], "op": item["op"]} for item in body]
                      + [{"block": owner, "line": item["line"], "op": item["op"]} for owner, item in setup],
                      host_blockers=[
                          {"code": "chunk-range", "detail": "The host must prove the full load is within its bounded input."},
                          {"code": "state-and-result", "detail": "Verify the surrounding mask/flags liveness, global index adjustment and Go ABI."},
                          {"code": "other-paths", "detail": "The short-input, first-block and page-boundary paths were not replaced or proved."},
                      ])
        return result
    result["unresolved"].append({"code": "reverse-shape", "detail": "No exact reverse dual-byte mask chunk matched this proposal."})
    return result
