"""Propose Plan 9 regions for manual review using reachable source instructions."""

from collections import defaultdict, deque
import re

from plan9_block_facts import GPR, operand


VECTOR_REGISTER = re.compile(r"[XYZ](?:[0-9]|[12][0-9]|3[01])\Z")
VECTOR_INDEX = re.compile(r"\([XYZ](?:[0-9]|[12][0-9]|3[01])\*[1248]\)")
MASK_REGISTER = re.compile(r"K[0-7]\Z")
VECTOR_MOVES = {"MOVOU", "MOVO", "VMOVDQU", "VMOVDQU8", "VMOVDQU16", "VMOVDQU32", "VMOVDQU64",
                "VMOVDQA", "VMOVDQA32", "VMOVDQA64"}
FULL_ZMM_LOADS = {"VMOVDQU8", "VMOVDQU16", "VMOVDQU32", "VMOVDQU64", "VMOVDQA32", "VMOVDQA64"}
FIRST_SET = {"BSFL", "BSFQ", "TZCNTL", "TZCNTQ"}
BYTE_EQUAL = {"PCMPEQB", "VPCMPEQB"}
BYTE_MASK = {"PMOVMSKB", "VPMOVMSKB"}
BYTE_LANES = {"X": 16, "Y": 32}


def opcode(item):
    return item["op"].split(".", 1)[0].upper()


def operands(item):
    return tuple(re.sub(r"\s+", "", arg) for arg in item.get("args", []))


def evidence(items):
    unique = {(block, item["line"], item["op"]): None for block, item in items}
    return [{"block": block, "line": line, "op": op}
            for block, line, op in sorted(unique, key=lambda key: key[1])]


def region(role, items):
    return {
        "role": role,
        "blocks": list(dict.fromkeys(block for block, _ in items)),
        "start_line": min(item["line"] for _, item in items),
        "end_line": max(item["line"] for _, item in items),
    }


def paired_loads(items, compare):
    args = operands(compare)
    if compare["op"] == "VPCMPB" and len(args) == 4:
        inputs, moves = args[1:3], FULL_ZMM_LOADS
    elif len(args) in (2, 3):
        inputs, moves = args[:2], VECTOR_MOVES
    else:
        return None
    loads = []
    registers = set()
    for item in items:
        args_load = operands(item)
        if item["op"] not in moves or len(args_load) != 2 or args_load[1] not in inputs:
            return None
        source = operand(args_load[0])
        if source["kind"] != "mem":
            return None
        registers.add(args_load[1])
        loads.append((item, source["address"]))
    if len(registers) != 2:
        return None
    (left, a), (right, b) = loads
    if not a["index"] or a["index"] != b["index"] or a["scale"] != 1 or b["scale"] != 1 or a["base"] == b["base"]:
        return None
    if not all(base and GPR.fullmatch(base) and base != "SP" for base in (a["base"], b["base"])):
        return None
    return (left, right), a["index"]


def loop_bound(loop, blocks, outgoing, cursor, width):
    for identifier in loop["blocks"]:
        branches = outgoing[identifier]
        if not (any(edge["kind"] == "taken" and edge["to"] == loop["header"] for edge in branches)
                and any(edge["to"] not in loop["blocks"] for edge in branches)):
            continue
        items = blocks[identifier]["instructions"]
        if len(items) < 3:
            continue
        advance, bound, backedge = items[-3:]
        add_args, cmp_args = operands(advance), operands(bound)
        if (opcode(advance) == "ADDQ" and len(add_args) == 2 and add_args[1] == cursor
                and operand(add_args[0]).get("value") == width
                and opcode(bound) == "CMPQ" and len(cmp_args) == 2 and cmp_args.count(cursor) == 1):
            return [(identifier, item) for item in (advance, bound, backedge)]
    return None


def predicate_mismatch(compare, test):
    """Recognize an unmasked ZMM byte not-equal comparison and its zero test."""
    if compare["op"] != "VPCMPB" or test["op"] != "KTESTQ":
        return None
    args = operands(compare)
    if len(args) != 4 or operand(args[0]).get("value") != 4:
        return None
    left, right, mask = args[1:]
    if (left == right or not all(arg.startswith("Z") and VECTOR_REGISTER.fullmatch(arg) for arg in (left, right))
            or not MASK_REGISTER.fullmatch(mask) or operands(test) != (mask, mask)):
        return None
    return (left, right), mask


def predicate_mask_transfer(item, mask):
    args = operands(item)
    if item["op"] == "KMOVQ" and len(args) == 2 and args[0] == mask and GPR.fullmatch(args[1]):
        return args[1]
    return None


def compare_mask(instructions):
    if len(instructions) >= 5:
        compare, test, branch = instructions[-3:]
        predicate = predicate_mismatch(compare, test)
        if predicate and branch["op"] in {"JNE", "JNZ"}:
            return (compare, test, branch), predicate[1], 64
    if len(instructions) < 6:
        return None
    compare, mask, test, branch = instructions[-4:]
    cmp_args, mask_args, test_args = operands(compare), operands(mask), operands(test)
    if not (opcode(branch) in {"JNE", "JNZ"} and opcode(compare) in BYTE_EQUAL
            and opcode(mask) in BYTE_MASK and len(mask_args) == 2 and len(test_args) == 2
            and cmp_args[-1:] == mask_args[:1]):
        return None
    vector, bits = mask_args
    width = BYTE_LANES.get(vector[:1])
    if not width or not VECTOR_REGISTER.fullmatch(vector) or not GPR.fullmatch(bits):
        return None
    all_equal = (1 << width) - 1
    masks = {all_equal, -1} if width == 32 else {all_equal}
    if opcode(test) != "XORL" or test_args[1] != bits or operand(test_args[0]).get("value") not in masks:
        return None
    return (compare, mask, test, branch), bits, width


def vector_prefix_proposals(function, blocks, outgoing):
    loops = sorted(function["loop_hints"], key=lambda loop: len(loop["blocks"]))
    proposals = []
    for block in blocks.values():
        instructions = block["instructions"]
        mask_info = compare_mask(instructions)
        if mask_info is None:
            continue
        mask_items, bits, width = mask_info
        identifier = block["id"]
        targets = [edge["to"] for edge in outgoing[identifier] if edge["kind"] == "taken"]
        if len(targets) != 1:
            continue
        mismatch = blocks[targets[0]]
        bit_items = mismatch["instructions"]
        if not bit_items:
            continue
        if width == 64:
            register = predicate_mask_transfer(bit_items[0], bits)
            if not register or len(bit_items) < 2:
                continue
            bit_evidence = bit_items[:2]
            scan_register, scan_opcodes = register, {"BSFQ", "TZCNTQ"}
        else:
            bit_evidence = bit_items[:1]
            scan_register, scan_opcodes = bits, FIRST_SET
        bit_scan = bit_evidence[-1]
        if opcode(bit_scan) not in scan_opcodes or operands(bit_scan)[:1] != (scan_register,):
            continue
        first = -(len(mask_items) + 2)
        loaded = paired_loads(instructions[first:first + 2], mask_items[0])
        if loaded is None:
            continue
        loads, cursor = loaded
        loop = next((loop for loop in loops if identifier in loop["blocks"]
                     and mismatch["id"] not in loop["blocks"]), None)
        if loop is None:
            continue
        guard = loop_bound(loop, blocks, outgoing, cursor, width)
        if guard is None:
            continue
        compare_items = [(identifier, item) for item in (*loads, *mask_items)] + guard
        mismatch_items = [(mismatch["id"], item) for item in bit_items]
        proposals.append({
            "pattern": "bounded-first-difference",
            "regions": [region("vector-compare-loop", compare_items), region("mismatch-index", mismatch_items)],
            "evidence": evidence(compare_items + [(mismatch["id"], item) for item in bit_evidence]),
            "unresolved": [
                "Prove both readable ranges, the loop bound, any already matched prefix, and all tail exits.",
                "Check that the bit mask and flags die at the region boundary or can be reconstructed.",
                "Verify exact first-difference or all-equal length and preserve the caller's length convention.",
            ],
        })
    return proposals


def scalar_loads(items, compare):
    addresses = []
    loads = []
    for arg in operands(compare):
        value = operand(arg)
        if value["kind"] == "gpr":
            name = value["name"]
            load = next((item for item in reversed(items)
                         if opcode(item) in {"MOVB", "MOVBLZX", "MOVBQZX"}
                         and len(operands(item)) == 2
                         and operand(operands(item)[1]).get("name") == name), None)
            if load is None:
                return None
            loads.append(load)
            value = operand(operands(load)[0])
        if value["kind"] != "mem":
            return None
        addresses.append(value["address"])
    if len(addresses) != 2:
        return None
    left, right = addresses
    bases = {left["base"], right["base"]}
    if (len(bases) != 2 or not all(base and GPR.fullmatch(base) and base != "SP" for base in bases)
            or left["index"] != right["index"] or left["scale"] != 1 or right["scale"] != 1):
        return None
    return loads, bases, left["index"]


def scalar_loop_bound(loop, blocks, outgoing, bases, index):
    increments = {}
    comparisons = []
    for identifier in loop["blocks"]:
        items = blocks[identifier]["instructions"]
        for item in items:
            op, args = opcode(item), operands(item)
            if op == "INCQ" or (op == "ADDQ" and len(args) == 2 and operand(args[0]).get("value") == 1):
                if args and GPR.fullmatch(args[-1]):
                    increments[args[-1]] = (identifier, item)
        if (len(items) >= 2 and opcode(items[-2]) == "CMPQ"
                and any(edge["to"] not in loop["blocks"] for edge in outgoing[identifier])
                and len(outgoing[identifier]) == 2):
            comparisons.append((identifier, items[-2], items[-1]))
    required = {index} if index else bases
    if not required <= increments.keys():
        return None
    for identifier, compare, branch in comparisons:
        counters = [arg for arg in operands(compare) if arg in increments and (index is None or arg == index)]
        if len(counters) == 1:
            relevant = required | set(counters)
            return [increments[arg] for arg in sorted(relevant)] + [(identifier, compare), (identifier, branch)]
    return None


def scalar_prefix_proposals(function, blocks, outgoing):
    proposals = []
    for loop in sorted(function["loop_hints"], key=lambda candidate: len(candidate["blocks"])):
        for identifier in loop["blocks"]:
            instructions = blocks[identifier]["instructions"]
            if len(instructions) < 3:
                continue
            compare, branch = instructions[-2:]
            if opcode(compare) != "CMPB" or opcode(branch) not in {"JNE", "JNZ"}:
                continue
            if not any(edge["kind"] == "taken" and edge["to"] not in loop["blocks"] for edge in outgoing[identifier]):
                continue
            loaded = scalar_loads(instructions[:-2], compare)
            if loaded is None:
                continue
            loads, bases, index = loaded
            guard = scalar_loop_bound(loop, blocks, outgoing, bases, index)
            if guard is None:
                continue
            items = [(identifier, item) for item in (*loads, compare, branch)] + guard
            proposals.append({
                "pattern": "bounded-first-difference",
                "regions": [region("scalar-compare-loop", items)],
                "evidence": evidence(items),
                "unresolved": [
                    "Prove both readable ranges and that the counter bounds every byte read.",
                    "Verify exact first-difference or all-equal length, including any adjustment by the caller.",
                    "Check the observable result, flags, cursor state, and any extra entry or exit paths.",
                ],
            })
            break
    return proposals


def gather(item):
    args = operands(item)
    return (opcode(item).startswith(("VPGATHER", "VGATHER")) and len(args) >= 2
            and VECTOR_REGISTER.fullmatch(args[-1]) and any(VECTOR_INDEX.search(arg) for arg in args[:-1]))


def writer_steps(item, remaining):
    args = operands(item)
    if (opcode(item).startswith(("VPSCATTER", "VSCATTER"))
            and any(VECTOR_INDEX.search(arg) for arg in args)):
        return [item]
    if len(args) != 2 or not (opcode(item).startswith("MOV") or opcode(item) in VECTOR_MOVES):
        return []
    if not (GPR.fullmatch(args[0]) or VECTOR_REGISTER.fullmatch(args[0])):
        return []
    target = operand(args[1])
    if target["kind"] != "mem":
        return []
    cursor = target["address"]["base"]
    if not cursor or cursor == "SP" or not GPR.fullmatch(cursor):
        return []
    advance = next((update for update in remaining
                    if opcode(update) in {"ADDQ", "INCQ"} and operands(update)[-1:] == (cursor,)), None)
    return [item, advance] if advance else []


def precompute_role(item):
    op = opcode(item)
    if op.startswith(("VPSLLV", "VPSRLV")):
        return "variable-shift"
    if op.startswith(("VPOR", "VPXOR")):
        return "merge"
    if op.startswith("VPADD"):
        return "length-arithmetic"
    return None


def register_key(arg):
    if VECTOR_REGISTER.fullmatch(arg):
        return "vec" + arg[1:]
    return operand(arg).get("name")


def transfer_lookup_value(item, values):
    """Track only explicit, simple register value flow for a review lead."""
    op, args = opcode(item), operands(item)
    if not args or op.startswith(("CMP", "TEST", "KTEST", "J")):
        return
    target = register_key(args[-1])
    if target is None:
        return
    if gather(item):
        values.add(target)
        return
    source_registers = [register_key(arg) for arg in args[:2]]
    if op.startswith(("XOR", "VPXOR")) and len(source_registers) == 2:
        if source_registers[0] is not None and source_registers[0] == source_registers[1]:
            values.discard(target)
            return
    simple = op in VECTOR_MOVES or op.startswith((
        "MOV", "VMOV", "VPEXTR", "VEXTRACT", "VPS", "VPAND", "VPOR", "VPXOR", "VPADD",
        "AND", "OR", "XOR", "ADD", "SHL", "SHR",
    ))
    sources = args[:-1] if op.startswith(("MOV", "V")) else args
    if simple and any(register_key(arg) in values for arg in sources):
        values.add(target)
    else:
        values.discard(target)


def find_writer(blocks, outgoing, loop, lookup_block, index):
    """Find packing and a store before returning to the loop entry."""
    members = set(loop["blocks"])
    pending = deque([(lookup_block, index, {}, set())])
    seen = {}
    while pending:
        block, start, incoming, values = pending.popleft()
        state = (block, start, frozenset(incoming))
        if state in seen and values <= seen[state]:
            continue
        seen.setdefault(state, set()).update(values)
        operations = blocks[block]["instructions"]
        packing = incoming.copy()
        values = values.copy()
        for pos in range(start, len(operations)):
            item = operations[pos]
            role = precompute_role(item)
            if role:
                packing.setdefault(role, (block, item))
            args = operands(item)
            carries_lookup = args and register_key(args[0]) in values
            if carries_lookup or len(packing) == 3:
                writer = writer_steps(item, operations[pos + 1:])
                if writer:
                    return list(packing.values()), [(block, step) for step in writer]
            transfer_lookup_value(item, values)
        for edge in outgoing[block]:
            if edge["to"] in members and edge["to"] != loop["header"]:
                pending.append((edge["to"], 0, packing, values))
    return None


def lookup_proposals(function, blocks, outgoing):
    proposals = []
    reviewed = set()
    for loop in function["loop_hints"]:
        for identifier in loop["blocks"]:
            if identifier in reviewed:
                continue
            operations = blocks[identifier]["instructions"]
            lookups = [(pos, item) for pos, item in enumerate(operations) if gather(item)]
            if not lookups:
                continue
            index, _ = lookups[0]
            result = find_writer(blocks, outgoing, loop, identifier, index)
            if result is None:
                continue
            reviewed.add(identifier)
            packing, writer = result
            store_block, store = writer[0]
            packing.sort(key=lambda pair: pair[1]["line"])
            lookup_items = [(identifier, item) for _, item in lookups
                            if store_block != identifier or item["line"] < store["line"]]
            regions = [region("indexed-lookup", lookup_items)]
            if packing:
                regions.append(region("precompute", packing))
            regions.append(region("writer", writer))
            proposals.append({
                "pattern": "indexed-lookup-and-ordered-writer",
                "regions": regions,
                "evidence": evidence(lookup_items + packing + writer),
                "unresolved": [
                    "Trace table indices, code widths and gather results across the loop, including pipelined batches.",
                    "Separate independent lookup and packing from carry, bit order and output position at the writer.",
                    "Verify bounds and masks, output capacity, and the unconsumed batch and tail fallback.",
                    "Measure whether separate vector preparation and an ordered writer improve the actual entry point.",
                ],
            })
            break
    return proposals


def discover_regions(cfg, scope):
    """Return review leads only, without claiming a match or candidate eligibility."""
    from plan9_last_byte_proof import discover_last_byte_regions
    from plan9_printable_proof import discover_printable_regions
    from plan9_signed_max_proof import discover_signed_max_regions
    from plan9_word_prefix_proof import discover_word_prefix_regions

    proposals = []
    digests = cfg.get("source_sha256", {})
    for function in scope["functions"]:
        if function["goarch"] != "amd64":
            continue
        blocks = {block["id"]: block for block in function["blocks"]}
        outgoing = defaultdict(list)
        for edge in function["edges"]:
            if edge.get("to") in blocks and edge["kind"] != "call":
                outgoing[edge["from"]].append(edge)
        source = {"file": function["file"], "sha256": digests.get(function["file"]), "goarch": function["goarch"]}
        candidates = {}
        discovered = [proposal for detector in (vector_prefix_proposals, scalar_prefix_proposals, lookup_proposals)
                      for proposal in detector(function, blocks, outgoing)]
        for detector in (discover_printable_regions, discover_last_byte_regions, discover_signed_max_regions,
                         discover_word_prefix_regions):
            discovered.extend(detector(function))
        for candidate in discovered:
            first_block = candidate["regions"][0]["blocks"][0]
            proposal_id = f"{candidate['pattern']}:{first_block}"
            candidates.setdefault(proposal_id, candidate)
        for proposal_id, candidate in candidates.items():
            proposals.append({"id": proposal_id, "function_id": function["id"],
                              "source": source, "status": "needs-review", **candidate})
    return {
        "schema_version": 1,
        "status": "region_proposals",
        "proposals": proposals,
        "summary": {"scoped_functions": len(scope["functions"]), "proposals": len(proposals)},
    }
