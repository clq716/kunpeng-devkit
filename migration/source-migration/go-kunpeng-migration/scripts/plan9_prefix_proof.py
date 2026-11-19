"""Check the fixed byte chunk of an amd64 first-difference loop."""

import re

from plan9_block_facts import GPR, operand
from plan9_region_discovery import FULL_ZMM_LOADS, VECTOR_REGISTER, operands, predicate_mask_transfer, predicate_mismatch
from plan9_region_scope import known_successor


VECTOR = re.compile(r"[XY](?:[0-9]|1[0-5])\Z")
WIDTH = {"X": 16, "Y": 32, "Z": 64}
LOAD_FORMS = {
    "MOVOU": {"X"},
    "MOVO": {"X"},
    "VMOVDQU": {"X", "Y"},
    "VMOVDQA": {"X", "Y"},
    **{op: {"Z"} for op in FULL_ZMM_LOADS},
}
LATCH_CONDITIONS = {
    branch: (relation, complement)
    for branches, relation, complement in (
        (("JLE", "JNG"), "signed <=", {"JG", "JGT", "JNLE"}),
        (("JL", "JLT", "JNGE"), "signed <", {"JGE", "JNL"}),
        (("JBE", "JNA", "JLS"), "unsigned <=", {"JA", "JHI", "JNBE"}),
        (("JB", "JC", "JCS", "JLO", "JNAE"), "unsigned <", {"JAE", "JCC", "JHS", "JNB", "JNC"}),
    )
    for branch in branches
}


def issue(code, detail):
    return {"code": code, "detail": detail}


def selected_instructions(block, role):
    return [
        ins for ins in block["instructions"]
        if role["start_line"] <= ins["line"] <= role["end_line"]
    ]


def loc(block, ins):
    return {"block": block["id"], "line": ins["line"], "op": ins["op"]}


def load_address(ins, vector_class):
    args = operands(ins)
    if len(args) != 2 or vector_class not in LOAD_FORMS.get(ins["op"], ()):
        return None
    register = VECTOR_REGISTER if vector_class == "Z" else VECTOR
    if not register.fullmatch(args[1]) or args[1][0] != vector_class:
        return None
    source = operand(args[0])
    if source["kind"] != "mem":
        return None
    address = source["address"]
    base, index = address["base"], address["index"]
    if (not base or base == "SP" or not GPR.fullmatch(base)
            or not index or not GPR.fullmatch(index) or address["scale"] != 1):
        return None
    return args[1], address


def inverted_equality_mask(compare, mask, invert):
    mask_args, invert_args = operands(mask), operands(invert)
    if len(mask_args) != 2 or len(invert_args) != 2:
        return None
    vector, mask_reg = mask_args
    if not VECTOR.fullmatch(vector) or not GPR.fullmatch(mask_reg):
        return None
    vector_class = vector[0]
    width = WIDTH[vector_class]
    if mask["op"] == "PMOVMSKB":
        compare_args = operands(compare)
        if compare["op"] != "PCMPEQB" or vector_class != "X" or len(compare_args) != 2:
            return None
        input_registers, destination = compare_args, compare_args[1]
    elif mask["op"] == "VPMOVMSKB":
        compare_args = operands(compare)
        if compare["op"] != "VPCMPEQB" or len(compare_args) != 3:
            return None
        input_registers, destination = compare_args[:2], compare_args[2]
    else:
        return None
    if destination != vector or invert["op"] != "XORL" or invert_args[1] != mask_reg:
        return None
    # PMOVMSKB exposes one bit per byte. XORL also clears the upper GPR bits.
    full = (1 << width) - 1
    invert_value = operand(invert_args[0]).get("value")
    if invert_value != full and not (width == 32 and invert_value == -1):
        return None
    return vector_class, input_registers, mask_reg


def pair_and_mask(items):
    """Establish bit i of the mask is one exactly when loaded byte i differs."""
    if len(items) == 5:
        predicate = predicate_mismatch(*items[2:4])
        mask_shape = ("Z", *predicate) if predicate else None
    elif len(items) == 6:
        mask_shape = inverted_equality_mask(*items[2:5])
    else:
        return None
    if not mask_shape or items[-1]["op"] not in {"JNE", "JNZ"}:
        return None
    vector_class, input_registers, mask_reg = mask_shape
    left, right = (load_address(item, vector_class) for item in items[:2])
    if not left or not right:
        return None
    loaded = {left[0], right[0]}
    if len(loaded) != 2 or set(input_registers) != loaded:
        return None
    a, b = left[1], right[1]
    if a["index"] != b["index"] or a["base"] == b["base"] or a["index"] in {a["base"], b["base"]}:
        return None
    reserved = {a["base"], b["base"], a["index"], "SP"}
    if mask_reg in reserved:
        return None
    return {"left": a, "right": b, "cursor": a["index"], "mask": mask_reg,
            "reserved": reserved, "width": WIDTH[vector_class]}


def branch_targets(graph, block):
    local = [edge for edge in graph["edges"] if edge["from"] == block["id"]]
    if len(local) != 2:
        return None
    targets = {edge["kind"]: known_successor(edge) for edge in local}
    if set(targets) != {"taken", "fallthrough"} or not all(targets.values()):
        return None
    return targets


def index_update(items, pair):
    full_mask = pair["width"] == 64
    if len(items) != (3 if full_mask else 2):
        return False
    register = predicate_mask_transfer(items[0], pair["mask"]) if full_mask else pair["mask"]
    scan, add = items[-2:]
    args = operands(scan)
    opcodes = {"BSFQ", "TZCNTQ"} if full_mask else {"BSFL", "BSFQ", "TZCNTL", "TZCNTQ"}
    if (not register or register in pair["reserved"] or scan["op"] not in opcodes or len(args) != 2
            or args[0] != register or not GPR.fullmatch(args[1]) or args[1] in pair["reserved"]):
        return False
    return add["op"] == "ADDQ" and operands(add) == (args[1], pair["cursor"])


def stride_update(instruction, pair):
    args = operands(instruction)
    return (instruction["op"] == "ADDQ" and len(args) == 2 and args[1] == pair["cursor"]
            and operand(args[0]).get("value") == pair["width"])


def check_guard(graph, blocks, compare, equal, pair):
    """Trace a shared limit check before the first and subsequent vector loads."""
    latch = equal["instructions"]
    if len(latch) != 3:
        return None
    _, check, branch = latch
    args = operands(check)
    condition = LATCH_CONDITIONS.get(branch["op"])
    if (not condition or check["op"] != "CMPQ" or len(args) != 2 or args[0] != pair["cursor"]
            or not GPR.fullmatch(args[1]) or args[1] in pair["reserved"] | {pair["mask"]}):
        return None
    relation, complement = condition
    targets = branch_targets(graph, equal)
    if not targets or targets["taken"] != compare["id"] or targets["fallthrough"] == compare["id"]:
        return None
    incoming = [edge for edge in graph["edges"]
                if known_successor(edge) == compare["id"] and edge["from"] != equal["id"]]
    if (len(incoming) != 1 or incoming[0]["kind"] != "fallthrough"
            or compare["id"] == graph["entry"] or graph.get("gaps")):
        return None
    entry = blocks[incoming[0]["from"]]
    code = entry["instructions"]
    if len(code) < 2:
        return None
    test, outside = code[-2:]
    entry_targets = branch_targets(graph, entry)
    if (not entry_targets or entry_targets["taken"] == compare["id"] or test["op"] != "CMPQ"
            or operands(test) != args or outside["op"] not in complement):
        return None
    proof = {
        "cursor": args[0], "limit": args[1],
        "relation": relation,
        "entry_check": loc(entry, test), "latch_check": loc(equal, check),
        "entry_branch": loc(entry, outside), "latch_branch": loc(equal, branch),
    }
    if len(code) >= 3:
        reserve = code[-3]
        reserve_args = operands(reserve)
        if (reserve["op"] == "SUBQ" and len(reserve_args) == 2 and reserve_args[1] == args[1]
                and operand(reserve_args[0]).get("value") == pair["width"]):
            proof["limit_subtracts_chunk"] = loc(entry, reserve)
    return proof


def scalar_addresses(items):
    if len(items) not in (3, 4) or items[-2]["op"] != "CMPB" or items[-1]["op"] not in {"JNZ", "JNE"}:
        return None
    loads = {}
    for ins in items[:-2]:
        args = operands(ins)
        if ins["op"] not in {"MOVB", "MOVBLZX", "MOVBQZX"} or len(args) != 2:
            return None
        source, target = map(operand, args)
        if source["kind"] != "mem" or target["kind"] != "gpr" or target.get("offset", 0):
            return None
        if target["name"] in loads:
            return None
        loads[target["name"]] = source
    used = set()
    sources = []
    for arg in operands(items[-2]):
        read = operand(arg)
        if read["kind"] == "gpr" and not read.get("offset", 0) and read["name"] in loads:
            used.add(read["name"])
            read = loads[read["name"]]
        if read["kind"] != "mem":
            return None
        sources.append(read["address"])
    if len(sources) != 2 or used != loads.keys():
        return None
    a, b = sources
    bases = {a["base"], b["base"]}
    index = a["index"]
    if (len(bases) != 2 or not all(base and base != "SP" and GPR.fullmatch(base) for base in bases)
            or index != b["index"] or index in bases or a["scale"] != 1 or b["scale"] != 1
            or used.intersection(bases | {index, "SP"})):
        return None
    return sources, bases, index, used


def unit_increment(ins):
    args = operands(ins)
    if ins["op"] == "INCQ" and len(args) == 1 and GPR.fullmatch(args[0]):
        return args[0]
    if (ins["op"] == "ADDQ" and len(args) == 2 and GPR.fullmatch(args[1])
            and operand(args[0]).get("value") == 1):
        return args[1]
    return None


def scalar_bound(graph, blocks, advance, suffix, compare_target, exit_target, cursor, modified):
    """Check the equality continuation has a count bound and a common exit."""
    bound_block = advance
    if len(suffix) == 1 and suffix[0]["op"] == "JMP":
        edges = [edge for edge in graph["edges"] if edge["from"] == advance["id"]]
        check_target = known_successor(edges[0]) if len(edges) == 1 and edges[0]["kind"] == "jump" else None
        if not check_target:
            return None
        bound_block = blocks[check_target]
        suffix = bound_block["instructions"]
    if len(suffix) != 2 or suffix[0]["op"] != "CMPQ":
        return None
    compare, branch = suffix
    args = operands(compare)
    if (len(args) != 2 or args[0] != cursor or not GPR.fullmatch(args[1])
            or args[1] == "SP" or args[1] in modified):
        return None
    targets = branch_targets(graph, bound_block)
    if not targets:
        return None
    condition = LATCH_CONDITIONS.get(branch["op"])
    if condition and targets == {"taken": compare_target, "fallthrough": exit_target}:
        relation = condition[0]
    elif targets == {"taken": exit_target, "fallthrough": compare_target}:
        relations = {rel for rel, inverses in LATCH_CONDITIONS.values() if branch["op"] in inverses}
        if len(relations) != 1:
            return None
        relation, = relations
    else:
        return None
    return {"cursor": cursor, "limit": args[1], "relation": relation,
            "check": loc(bound_block, compare), "branch": loc(bound_block, branch)}


def scalar_prefix(graph, blocks, role, result):
    scan = blocks[role["blocks"][0]]
    items = selected_instructions(scan, role)
    compared = scalar_addresses(items)
    targets = branch_targets(graph, scan)
    if not compared or not targets or targets["fallthrough"] == targets["taken"] or items[-1] != scan["instructions"][-1]:
        result["unresolved"].append(issue("scalar-compare-not-proved", "No exact pair of scalar byte reads and mismatch edge."))
        return result
    addresses, bases, index, loaded = compared
    advance, exit_block = blocks[targets["fallthrough"]], blocks[targets["taken"]]
    updates = {}
    suffix = advance["instructions"]
    for ins in advance["instructions"]:
        register = unit_increment(ins)
        if register is None:
            break
        if register in updates:
            break
        updates[register] = ins
        suffix = suffix[1:]
    counters = set(updates) - bases
    cursor = index or (next(iter(counters)) if len(counters) == 1 else None)
    expected = {index} if index else bases | {cursor}
    if not cursor or cursor == "SP" or cursor in loaded or set(updates) != expected:
        result["unresolved"].append(issue("scalar-counter-not-proved", "The equality edge does not advance the same offset by one."))
        return result
    guard = scalar_bound(graph, blocks, advance, suffix, scan["id"], exit_block["id"], cursor, set(updates) | loaded)
    exit_code = exit_block["instructions"]
    if not guard or not exit_code:
        result["unresolved"].append(issue("scalar-exit-not-proved", "No shared, unadjusted cursor exit for mismatch and a reached bound."))
        return result
    args = operands(exit_code[0])
    source, output = map(operand, args) if len(args) == 2 else ({}, {})
    returns_cursor = (len(exit_code) == 2 and exit_code[0]["op"] == "MOVQ" and exit_code[1]["op"] == "RET"
                      and len(args) == 2 and args[0] == cursor and output.get("address", {}).get("base") == "FP")
    parents = {loop["parent"] for loop in graph["loop_hints"] if loop.get("parent")
               and scan["id"] in loop["blocks"] and exit_block["id"] not in loop["blocks"]}
    nested = any(loop["id"] in parents and exit_block["id"] in loop["blocks"] for loop in graph["loop_hints"])
    commits_cursor = (nested and exit_code[0]["op"] in {"MOVQ", "MOVL", "MOVW", "MOVB"}
                      and source.get("name") == cursor and output.get("kind") == "mem")
    if not (returns_cursor or commits_cursor):
        result["unresolved"].append(issue("scalar-exit-not-proved", "The common exit does not preserve the byte cursor."))
        return result
    comparison = f"{scan['id']}:{items[0]['line']}-{items[-1]['line']}"
    facts = {
        "operation": ("first-difference", f"{comparison} finds a mismatch before the cursor advances."),
        "element_bits": (8, f"{comparison} loads and compares bytes."),
        "access": ("contiguous", f"{comparison} reads one byte per input at the loop cursor."),
        "bounds": ("bounded", "The local operation reads exactly one byte per input."),
        "result": ("first-difference-or-length", f"The mismatch edge leaves {cursor} unchanged; the equality edge increments it once before the common exit."),
        "effects": ("read-only", "The byte comparison and cursor update perform no memory writes; the shared host exit records the cursor."),
        "dependency": ("early-exit", f"{comparison} exits on the first mismatch."),
        "chunk_bytes": (1, f"{comparison} compares exactly one byte."),
    }
    locations = [loc(scan, ins) for ins in items] + [loc(advance, ins) for ins in updates.values()]
    locations.extend([guard["check"], guard["branch"]])
    if returns_cursor:
        locations.append(loc(exit_block, exit_code[0]))
    result.update(
        proved_scope="chunk",
        semantic_facts={key: {"value": value, "evidence": evidence} for key, (value, evidence) in facts.items()},
        evidence=sorted(locations, key=lambda item: item["line"]),
        chunk={"bytes": 1, "left": addresses[0], "right": addresses[1], "cursor": cursor},
        loop_guard=guard,
        host_blockers=[
            issue("caller-readable-span", "Prove the entry guard, both readable ranges, and no cursor arithmetic wrap."),
            issue("host-binding", f"Bind the initial counter and pointers; return the cursor to {exit_block['id']}, "
                  "preserving zero iterations, the original consumer/store and live state."),
        ],
    )
    return result


def prove_prefix(graph, proposal):
    """Prove a local chunk, leaving facts about the caller and rewrite explicit."""
    result = {"semantic_facts": {}, "evidence": [], "proved_scope": "none",
              "unresolved": [], "host_blockers": []}
    roles = {region["role"]: region for region in proposal["regions"]}
    blocks = {block["id"]: block for block in graph["blocks"]}
    if graph["goarch"] == "amd64" and "scalar-compare-loop" in roles:
        return scalar_prefix(graph, blocks, roles["scalar-compare-loop"], result)
    loop, mismatch = roles.get("vector-compare-loop"), roles.get("mismatch-index")
    if graph["goarch"] != "amd64" or not loop or not mismatch:
        result["unresolved"].append(issue("unsupported-prefix-form", "No supported amd64 vector prefix form."))
        return result
    compare = blocks[loop["blocks"][0]]
    mismatch_block = blocks[mismatch["blocks"][0]]
    items = selected_instructions(compare, loop)
    pair = pair_and_mask(items)
    if pair is None or items[-1] != compare["instructions"][-1]:
        result["unresolved"].append(issue("mask-not-proved", "The full-width loads, equality mask, or mismatch branch do not agree."))
        return result
    targets = branch_targets(graph, compare)
    if not targets or targets["taken"] != mismatch_block["id"] or targets["fallthrough"] not in loop["blocks"]:
        result["unresolved"].append(issue("mismatch-path-not-proved", "No unique taken mismatch edge and equal-path fallthrough."))
        return result
    equal = blocks[targets["fallthrough"]]
    width = pair["width"]
    count = 3 if width == 64 else 2
    mismatch_items = selected_instructions(mismatch_block, mismatch)[:count]
    if (not index_update(mismatch_items, pair) or mismatch_items != mismatch_block["instructions"][:count]
            or not equal["instructions"] or not stride_update(equal["instructions"][0], pair)):
        result["unresolved"].append(issue("returned-index-not-proved", "Both edges must advance the same cursor by the first differing index or the chunk width."))
        return result
    guard = check_guard(graph, blocks, compare, equal, pair)
    same = equal["instructions"][0]
    scan, add = mismatch_items[-2:]
    comparison = f"{compare['id']}:{items[0]['line']}-{items[-1]['line']}"
    exits = f"{mismatch_block['id']}:{scan['line']},{add['line']} and {equal['id']}:{same['line']}"
    facts = {
        "operation": ("first-difference", f"{comparison} creates a byte mismatch mask and tests it before changing the cursor."),
        "element_bits": (8, f"{comparison} compares and extracts one mask bit per byte."),
        "access": ("contiguous", f"{comparison} reads two complete vector chunks at a shared byte offset."),
        "bounds": ("bounded", f"The local operation covers exactly {width} bytes per input; caller readable ranges are not inferred."),
        "result": ("first-difference-or-length", f"{exits} advance by the lowest set mask bit on mismatch and {width} on equality."),
        "effects": ("read-only", f"{comparison} and the index updates at {exits} perform no memory writes."),
        "dependency": ("early-exit", f"{comparison} takes the mismatch edge before the equal-path stride."),
        "chunk_bytes": (width, f"{comparison} uses {width}-byte input vectors and a {width}-bit mismatch mask."),
    }
    evidence = [loc(compare, ins) for ins in items] + [loc(mismatch_block, ins) for ins in mismatch_items]
    evidence.append(loc(equal, same))
    if guard:
        evidence.extend(value for value in guard.values() if isinstance(value, dict))
    result.update(
        proved_scope="chunk",
        semantic_facts={name: {"value": value, "evidence": evidence} for name, (value, evidence) in facts.items()},
        evidence=sorted(evidence, key=lambda item: item["line"]),
        chunk={"bytes": width, "left": pair["left"], "right": pair["right"], "cursor": pair["cursor"]},
        loop_guard=guard,
        host_blockers=[
            issue("caller-readable-span", "Prove both readable spans and any source alignment preconditions; preserve the incoming bound and exclude cursor/limit arithmetic wrap."),
            issue("host-binding", "Bind the local offset to the original cursor and preserve the equal/mismatch continuation, original tail paths, and live registers and flags."),
        ],
    )
    if guard is None:
        result["host_blockers"].append(issue("loop-guard-unproved", "No matching entry and latch guards were proved for this reusable chunk."))
    if any(known_successor(edge) == mismatch_block["id"] and edge["from"] != compare["id"] for edge in graph["edges"]):
        result["host_blockers"].append(issue("shared-mismatch-exit", "Other edges enter the mismatch continuation; this proof only covers the edge from the unmasked full-width comparison."))
    return result
