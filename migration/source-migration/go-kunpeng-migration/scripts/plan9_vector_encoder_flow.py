"""Trace AVX lookup producers into a bitstream writer for encoder matching."""

from collections import defaultdict

MOVES = {"VMOVDQU", "VMOVDQU32", "VMOVDQU64", "VMOVDQA", "VMOVDQA32", "VMOVDQA64"}
AND = {"VPAND", "VPANDD"}
SHIFT = {"VPSRLD"}
OUTPUT_WRITES = {"VPSCATTERQQ", "VEXTRACTI128", "VMOVDQU", "VMOVDQU32", "VMOVDQU64"}


def vector_unit(register):
    if register and register[0] in "XYZ" and register[1:].isdigit():
        return "Z" + register[1:]


def reg(operand):
    return vector_unit(operand.get("register"))


def source_defs(ins, register, by_id, flow):
    if register:
        for ident in sorted(flow.defs(ins["id"], register)):
            node = by_id.get(ident)
            if node and not node.get("gaps"):
                yield node


def direct_load(ins, register, by_id, flow):
    for source in source_defs(ins, register, by_id, flow):
        reads = source.get("memory", [])
        if len(reads) != 1 or reads[0]["access"] != "read":
            continue
        address = source["operands"][reads[0]["operand"]]
        if (
            source["op"] in MOVES
            and address.get("base")
            and not address.get("symbol")
            and not address.get("index")
        ):
            yield source


def index_sources(lookup, read, by_id, flow):
    index = vector_unit(read.get("index"))
    for source in source_defs(lookup, index, by_id, flow):
        args = source["operands"]
        semantic = source.get("lane_effect", {})
        if semantic.get("operation") == "zero-extend" and source["op"].split(".")[0] == "VPMOVZXBD":
            for load in direct_load(source, reg(args[0]), by_id, flow):
                yield load["id"], "bytes", 0, [source["id"]]
        if source["op"] not in AND or len(args) != 3:
            continue
        for operand in args[:2]:
            register = reg(operand)
            for load in direct_load(source, register, by_id, flow):
                yield load["id"], "tokens", 0, [source["id"]]
            for shift in source_defs(source, register, by_id, flow):
                if shift["op"] in SHIFT and 0 < shift["operands"][0].get("value", 0) < 32:
                    for load in direct_load(shift, reg(shift["operands"][1]), by_id, flow):
                        yield load["id"], "tokens", shift["operands"][0]["value"], [source["id"], shift["id"]]


def projections(lookup, by_id, flow):
    """Find separate length and payload consumers of the same gather result."""
    destination = reg(lookup["operands"][lookup["lane_effect"]["output"]])
    lengths, codes = set(), set()
    for ident in flow.uses(lookup["id"], destination):
        node = by_id.get(ident)
        if not node or node["gaps"]:
            continue
        args = node["operands"]
        if (
            node["op"] in SHIFT
            and len(args) == 3
            and type(args[0].get("value")) is int
            and 0 < args[0]["value"] < 32
            and reg(args[1]) == destination
        ):
            lengths.add(ident)
        if node["op"] in AND and len(args) == 3 and sum(reg(x) == destination for x in args[:2]) == 1:
            codes.add(ident)
    return lengths, codes


def feeds_writer(starts, by_id, flow, writers):
    """Follow graph dependencies through moves, packing and pointer arithmetic."""
    found = set()
    visited = set(starts)
    remaining = list(starts)
    while remaining:
        ident = remaining.pop()
        node = by_id[ident]
        for register in node["writes"]:
            if register in {"CF", "PF", "AF", "ZF", "SF", "OF"} or register.startswith("K"):
                continue
            for use in flow.uses(ident, register) - visited:
                target = by_id.get(use)
                if target and not target["gaps"]:
                    if use in writers:
                        found.add(use)
                    visited.add(use)
                    remaining.append(use)
    return found


def lookup_groups(by_id, flow):
    groups = defaultdict(list)
    for ident, node in by_id.items():
        lane = node.get("lane_effect", {})
        if lane.get("operation") != "gather" or lane.get("lane_bits") != 32 or node["gaps"]:
            continue
        memory = [arg for arg in node["operands"] if arg.get("kind") == "memory"]
        if len(memory) != 1 or memory[0].get("scale") != 4 or not memory[0].get("base"):
            continue
        address = memory[0]
        length, payload = projections(node, by_id, flow)
        if not length:
            continue
        for input_load, kind, shift, index_nodes in index_sources(node, address, by_id, flow):
            groups[input_load, kind].append(
                {
                    "gather": ident,
                    "shift": shift,
                    "address": address,
                    "length": length,
                    "payload": payload,
                    "nodes": index_nodes,
                }
            )
    return groups


def is_output_write(node):
    if node["op"] not in OUTPUT_WRITES or node["gaps"]:
        return False
    return any(
        m.get("access") == "write" and node["operands"][m["operand"]].get("base")
        for m in node.get("memory", [])
    )


def proposals(fn, blocks, flow):
    by_id = {node["id"]: node for block in blocks for node in block["instructions"]}
    if not any(node.get("lane_effect", {}).get("operation") == "gather" for node in by_id.values()):
        return
    groups = lookup_groups(by_id, flow)
    writers = {node["id"] for node in by_id.values() if is_output_write(node)}
    loops = [r for r in fn["regions"] if r["kind"] == "loop"]
    emitted = set()
    for (input_load, kind), entries in groups.items():
        for main in entries:
            if main["shift"] or not main["payload"]:
                continue
            others = (
                [None]
                if kind == "bytes"
                else [
                    other
                    for other in entries
                    if other["shift"]
                    and other["gather"] != main["gather"]
                    and (other["address"]["base"], other["address"].get("offset", 0))
                    != (main["address"]["base"], main["address"].get("offset", 0))
                ]
            )
            for other in others:
                lookups = [main] if other is None else [main, other]
                gather_ids = {item["gather"] for item in lookups}
                length = set().union(*(item["length"] for item in lookups))
                code_writers = feeds_writer(main["payload"], by_id, flow, writers)
                used_writers = code_writers & feeds_writer(length, by_id, flow, writers)
                if other is not None:
                    used_writers &= feeds_writer(other["length"], by_id, flow, writers)
                for loop in loops:
                    members = set(loop["instructions"])
                    sinks = used_writers & members
                    family = "table-code-encode" if kind == "bytes" else "packed-token-encode"
                    key = loop["id"], family
                    if key in emitted or not sinks or not gather_ids <= members:
                        continue
                    emitted.add(key)
                    evidence = {input_load, *gather_ids, *main["payload"], *length, *sinks}
                    evidence.update(ref for item in lookups for ref in item["nodes"])
                    yield {
                        "scope": "loop",
                        "family": family,
                        "blocks": loop["blocks"],
                        "instructions": loop["instructions"],
                        "evidence": sorted(evidence),
                        "facts": {
                            "vector_input_load": input_load,
                            "vector_lookups": [
                                {
                                    "instruction": item["gather"],
                                    "index_shift": item["shift"],
                                    "address": item["address"],
                                }
                                for item in lookups
                            ],
                            "length_projections": {
                                i: by_id[i]["operands"][0]["value"] for i in sorted(length)
                            },
                            "writer_stores": sorted(sinks),
                        },
                        "requirements": ["graph-ordered-bitstream-writer"],
                        "coverage": {
                            "kind": "vector-encoder-producer",
                            "entry": loop["header"],
                            "source_gaps": loop["gaps"],
                            "required_writer_proof": [
                                "bit order and carry across iterations",
                                "ordered effects of overlapping or masked writes",
                                "capacity exit, exact consumed count and residual state",
                            ],
                        },
                    }
