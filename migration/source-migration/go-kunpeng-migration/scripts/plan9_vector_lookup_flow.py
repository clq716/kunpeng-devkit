"""Prove the full-mask byte lookup with a contiguous observable result."""

import re

from plan9_flow import UnknownShape, require


def mask_constant(node, register, code, flow, depth=3):
    if not depth:
        return None
    definitions = flow.defs(node["id"], register)
    if len(definitions) != 1:
        return None
    definition = code.get(next(iter(definitions)))
    if not definition or definition["gaps"]:
        return None
    operands = definition["operands"]
    values = [operand.get("register") for operand in operands]
    operation = definition["op"]
    if operation[-1:] not in ("B", "W", "D", "Q") or not values or values[-1] != register:
        return None
    width = {"B": 8, "W": 16, "D": 32, "Q": 64}[operation[-1]]
    bits = (1 << width) - 1
    if operation[:-1] in ("KXOR", "KXNOR") and len(values) == 3 and values[0] == values[1]:
        return bits if operation.startswith("KXNOR") else 0
    if operation[:-1] == "KNOT" and len(values) == 2:
        value = mask_constant(definition, values[0], code, flow, depth - 1)
        return None if value is None else ~value & bits
    return None


def full_mask(ins, effect, lanes, code, flow):
    mask = effect.get("mask")
    if not mask:
        return
    require(mask["mode"] == "bit")
    register = ins["operands"][mask["operand"]].get("register")
    require(register and re.fullmatch(r"K[1-7]", register))
    value = mask_constant(ins, register, code, flow)
    active = (1 << lanes) - 1
    require(value is not None and value & active == active)


def vector_register(ins, position):
    raw = ins["operands"][position].get("register", "")
    require(re.fullmatch(r"[XYZ]\d+", raw))
    return "Z" + raw[1:]


def contiguous(ins, direction, width):
    require(len(ins["memory"]) == 1)
    (access,) = ins["memory"]
    address = access["address"]
    require(access["access"] == direction and access["width_bits"] == width)
    require(address.get("base") and not any(address.get(k) for k in ("index", "symbol", "shift")))
    return address


def prove(block, window, code, flow):
    load, extend, gather, store = window
    widen = extend.get("lane_effect", {})
    indexed = gather.get("lane_effect", {})
    lanes = widen.get("lanes")
    require(
        widen.get("operation") == "zero-extend"
        and widen.get("lane_bits") == 32
        and widen.get("source_lane_bits") == 8
        and lanes in {4, 8, 16}
        and indexed.get("operation") == "gather"
        and indexed.get("lanes") == lanes
        and indexed.get("lane_bits") == indexed.get("index_bits") == 32
    )
    require(load["op"] in {"VMOVDQU", "VMOVDQU8", "VMOVDQU32", "VMOVDQU64", "MOVOU"})
    require(store["op"] in {"VMOVDQU", "VMOVDQU32", "VMOVDQU64", "MOVOU"})
    require(len(load["operands"]) == len(store["operands"]) == 2)
    source = contiguous(load, "read", lanes * 8)
    target = contiguous(store, "write", lanes * 32)
    full_mask(extend, widen, lanes, code, flow)
    full_mask(gather, indexed, lanes, code, flow)
    require(len(gather["memory"]) == 1)
    (memory,) = gather["memory"]
    table = memory["address"]
    require(
        memory["access"] == "read"
        and memory["width_bits"] == 32
        and table.get("scale") == 4
        and table.get("base")
        and not any(table.get(k) for k in ("symbol", "shift"))
    )
    narrow = vector_register(extend, widen["inputs"][0])
    require(narrow == vector_register(load, 1) and flow.defs(extend["id"], narrow) == {load["id"]})
    index = vector_register(extend, widen["output"])
    require(re.fullmatch(r"[XYZ]\d+", table.get("index", "")))
    require("Z" + table["index"][1:] == index and flow.defs(gather["id"], index) == {extend["id"]})
    value = vector_register(gather, indexed["output"])
    require(
        index != value
        and value == vector_register(store, 0)
        and flow.defs(store["id"], value) == {gather["id"]}
    )
    ids = {ins["id"] for ins in window}
    for position, ins in enumerate(window):
        require(not ins["gaps"])
        if position:
            require(flow.successors(window[position - 1]["id"]) == {ins["id"]: "next"})
        require(all(not (flow.uses(ins["id"], reg) - ids) for reg in ins["writes"]))
    return {
        "family": "u8-indexed-u32-lookup",
        "scope": "chunk",
        "blocks": [block["id"]],
        "instructions": [i["id"] for i in window],
        "subregion_id": load["id"].rsplit("/", 1)[1] + "-byte-lookup",
        "facts": {
            "source": source,
            "table": {k: v for k, v in table.items() if k not in {"index", "scale"}},
            "output": target,
            "elements": lanes,
            "max_elements": lanes,
            "min_elements": lanes,
        },
        "requirements": ["ordinary-lookup-spans-and-disjoint-output", "lookup-address-binding"],
        "coverage": {"kind": "vector-byte-lookup", "consumption": {"elements": lanes, "tail": "none"}},
    }


def recognize(fn, reached, flow):
    if any(edge.get("unresolved_reason") for edge in fn["edges"]):
        return
    code = {ins["id"]: ins for block in reached for ins in block["instructions"]}
    for block in reached:
        instructions = block["instructions"]
        for pos, ins in enumerate(instructions[2:-1], start=2):
            if ins.get("lane_effect", {}).get("operation") != "gather":
                continue
            try:
                yield prove(block, instructions[pos - 2 : pos + 2], code, flow)
            except UnknownShape:
                continue
