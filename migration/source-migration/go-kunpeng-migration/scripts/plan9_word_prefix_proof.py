"""Prove an isolated eight-byte first-difference operation in amd64 Plan 9."""

from collections import defaultdict

from plan9_block_facts import GPR, operand
from plan9_region_discovery import evidence, operands, region
from plan9_region_scope import known_successor


PATTERN = "word-first-difference"
WORD_BYTES = 8
EQUAL_BRANCHES = {"JE", "JEQ", "JZ"}
UNEQUAL_BRANCHES = {"JNE", "JNZ"}


def memory(arg):
    parsed = operand(arg)
    return parsed["address"] if parsed["kind"] == "mem" else None


def comparison_pair(items):
    """Recognize two little-endian word reads whose XOR alone determines ZF."""
    if len(items) < 3 or items[-1]["op"] not in EQUAL_BRANCHES | UNEQUAL_BRANCHES:
        return None
    xor_at = len(items) - (3 if items[-2]["op"] == "TESTQ" else 2)
    args = operands(items[xor_at])
    if xor_at < 1 or items[xor_at]["op"] != "XORQ" or len(args) != 2 or not GPR.fullmatch(args[1]):
        return None
    right_arg, mask = args
    if xor_at == len(items) - 3 and operands(items[-2]) != (mask, mask):
        return None
    right = memory(right_arg)
    right_register = None
    if not right:
        if xor_at < 2 or not GPR.fullmatch(right_arg) or right_arg == mask:
            return None
        right_load = items[xor_at - 1]
        right_args = operands(right_load)
        if right_load["op"] != "MOVQ" or len(right_args) != 2 or right_args[1] != right_arg:
            return None
        right = memory(right_args[0])
        right_register = right_arg
    first = xor_at - (2 if right_register else 1)
    left_load = items[first]
    left_args = operands(left_load)
    if left_load["op"] != "MOVQ" or len(left_args) != 2 or left_args[1] != mask:
        return None
    left = memory(left_args[0])
    if not left or not right:
        return None
    cursor = left["index"]
    bases = {left["base"], right["base"]}
    if (not cursor or left["index"] != right["index"] or cursor in bases or len(bases) != 2
            or not all(reg and GPR.fullmatch(reg) and reg != "SP" for reg in bases)
            or any(addr["displacement"] or addr["symbol"] or addr["scale"] != 1 for addr in (left, right))):
        return None
    reserved = bases | {cursor, "SP"}
    if mask in reserved or right_register in reserved:
        return None
    return items[first:], left, right, cursor, mask, reserved


def cursor_update(item, cursor, source=None, displacement=0):
    args = operands(item)
    if len(args) != 2 or args[1] != cursor:
        return None
    op = item["op"]
    if op in {"ADDQ", "ADDL"}:
        adjustment = args[0] if source is not None else operand(args[0]).get("value")
        expected = source if source is not None else displacement
        if adjustment == expected:
            return 64 if op.endswith("Q") else 32
    elif op in {"LEAQ", "LEAL"}:
        address = memory(args[0])
        if (address and address["symbol"] is None and address["base"] == cursor and address["index"] == source
                and address["displacement"] == displacement and address["scale"] == 1):
            return 64 if op.endswith("Q") else 32
    return None


def remaining_decrement(ins, protected):
    args = operands(ins)
    if len(args) != 2 or not GPR.fullmatch(args[1]) or args[1] in protected:
        return False
    if ins["op"] in {"SUBQ", "SUBL"}:
        return operand(args[0]).get("value") == WORD_BYTES
    return ins["op"] in {"LEAQ", "LEAL"} and cursor_update(ins, args[1], displacement=-WORD_BYTES) is not None


def equal_update(items, cursor, protected):
    if items and remaining_decrement(items[0], protected):
        offset = 1
    else:
        offset = 0
    if len(items) <= offset:
        return None
    width = cursor_update(items[offset], cursor, displacement=WORD_BYTES)
    return (items[:offset + 1], width) if width else None


def mismatch_update(items, cursor, mask, reserved):
    if len(items) < 3:
        return None
    scan, shift, adjust = items[:3]
    args = operands(scan)
    if (scan["op"] not in {"BSFQ", "TZCNTQ"} or len(args) != 2 or args[0] != mask
            or not GPR.fullmatch(args[1]) or args[1] in reserved):
        return None
    index = args[1]
    shift_args = operands(shift)
    if (shift["op"] not in {"SHRQ", "SHRL", "SARQ", "SARL"} or len(shift_args) != 2
            or shift_args[1] != index or operand(shift_args[0]).get("value") != 3):
        return None
    width = cursor_update(adjust, cursor, index)
    return (items[:3], width) if width else None


def word_chunks(graph, start=None):
    # A skipped source directive may change the decoded code or omit an
    # instruction between the conditional branch and the first visible update.
    if graph["goarch"] != "amd64" or any("from" not in gap for gap in graph.get("gaps", ())):
        return
    blocks = {block["id"]: block["instructions"] for block in graph["blocks"]}
    outgoing = defaultdict(list)
    for edge in graph["edges"]:
        if start is None or edge["from"] == start:
            outgoing[edge["from"]].append(edge)
    candidates = blocks if start is None else (start,) if start in blocks else ()
    for block in candidates:
        items = blocks[block]
        compared = comparison_pair(items)
        if compared is None or len(outgoing[block]) != 2:
            continue
        targets = {edge["kind"]: known_successor(edge) for edge in outgoing[block]}
        if set(targets) != {"taken", "fallthrough"} or not all(target in blocks for target in targets.values()):
            continue
        equal, different = targets["taken"], targets["fallthrough"]
        if items[-1]["op"] in UNEQUAL_BRANCHES:
            equal, different = different, equal
        if len({block, equal, different}) != 3:
            continue
        code, left, right, cursor, mask, reserved = compared
        equal_path = equal_update(blocks[equal], cursor, reserved | {mask})
        difference_path = mismatch_update(blocks[different], cursor, mask, reserved)
        if not equal_path or not difference_path or equal_path[1] != difference_path[1]:
            continue
        compared_items = [(block, ins) for ins in code]
        equal_items = [(equal, ins) for ins in equal_path[0]]
        mismatch_items = [(different, ins) for ins in difference_path[0]]
        regions = [region("word-comparison", compared_items), region("mismatch-index", mismatch_items),
                   region("equal-width", equal_items)]
        yield regions, evidence(compared_items + mismatch_items + equal_items), {
            "bytes": WORD_BYTES, "left": left, "right": right, "cursor": cursor,
            "cursor_bits": equal_path[1],
        }


def discover_word_prefix_regions(function):
    return [{"pattern": PATTERN, "regions": regions, "evidence": locations,
             "unresolved": ["Review caller readable bounds, remaining count, tail and live state before integrating."]}
            for regions, locations, _ in word_chunks(function)]


def prove_word_prefix(graph, proposal):
    """Verify a local fixed-width prefix length, leaving the host region pending."""
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none",
              "unresolved": [], "host_blockers": []}
    expected = proposal.get("regions", ())
    selections = expected[0].get("blocks", ()) if expected else ()
    for regions, locations, chunk in word_chunks(graph, selections[0] if selections else ""):
        if regions != expected:
            continue
        comparison, mismatch, equality = regions
        compared = f"Lines {comparison['start_line']}–{comparison['end_line']}"
        adjustments = f"Lines {mismatch['start_line']}–{mismatch['end_line']} and {equality['start_line']}–{equality['end_line']}"
        facts = {
            "operation": ("first-difference", f"{compared} branch on the XOR of two contiguous little-endian words."),
            "element_bits": (8, f"{adjustments} turn the least-significant differing bit into its byte index."),
            "access": ("contiguous", f"{compared} read a contiguous word from each input at a shared byte offset."),
            "bounds": ("bounded", "The isolated operation reads exactly eight bytes from each input."),
            "result": ("first-difference-or-length", f"{adjustments} advance by (first differing bit >> 3) or eight on equality."),
            "effects": ("read-only", "The comparison and both cursor updates perform no memory writes."),
            "dependency": ("early-exit", f"{compared} split mismatch and equality before the equal-path stride."),
            "chunk_bytes": (WORD_BYTES, f"{compared} use 64-bit loads and XOR."),
        }
        result.update(proved_scope="chunk", chunk=chunk, evidence=locations,
                      semantic_facts={key: {"value": value, "evidence": source} for key, (value, source) in facts.items()},
                      host_blockers=[
                          {"code": "caller-readable-span", "detail": "Prove both input spans contain eight readable bytes at the call site."},
                          {"code": "host-binding", "detail": "Bind the local prefix length to the original cursor, exclude wrap, and preserve the remaining count, exits, tail and live flags or registers."},
                      ])
        return result
    result["unresolved"].append({"code": "word-shape", "detail": "An exact bounded word comparison and both cursor updates were not proved."})
    return result
