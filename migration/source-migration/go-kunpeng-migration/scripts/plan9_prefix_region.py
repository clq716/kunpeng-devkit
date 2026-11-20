"""Recognize an interior mismatch-mask loop and adapt the existing prefix blocks to its cursor."""

import re

from plan9_bindings import bind_value, register_name
from plan9_flow import UnknownShape, require
from plan9_operators_recognize import REG, argv


def gpr(raw):
    require(re.fullmatch(REG, raw))
    return raw


def check_branch(branch, comparison, flow):
    require(branch["reads"] and not branch["gaps"])
    require(all(flow.defs(branch["id"], flag) == {comparison["id"]} for flag in branch["reads"]))


def edges_of(fn, blocks, block, flow):
    code = blocks[block]["instructions"]
    for index, following in enumerate(code[1:]):
        require(flow.successors(code[index]["id"]) == {following["id"]: "next"})
    branches = [e for e in fn["edges"] if e["from"] == block]
    require(all(e.get("to") in blocks and not e.get("unresolved_reason") for e in branches))
    targets = {e["kind"]: e["to"] for e in branches}
    require(len(branches) == len(targets) and len(set(targets.values())) == len(targets))
    require(
        flow.successors(code[-1]["id"]) == {blocks[t]["instructions"][0]["id"]: k for k, t in targets.items()}
    )
    return targets


def vector_load(ins, op, lane, width):
    require(ins["op"] == op and len(ins["operands"]) == 2)
    mem, vector = ins["operands"]
    require(
        mem.get("kind") == "memory"
        and mem.get("scale") == 1
        and not any(mem.get(k) for k in ("offset", "symbol", "shift"))
        and re.fullmatch(lane + r"\d+", vector.get("register", ""))
        and len(ins["memory"]) == 1
        and ins["memory"][0]["operand"] == 0
        and ins["memory"][0]["access"] == "read"
        and ins["memory"][0]["width_bits"] == width * 8
    )
    return gpr(mem.get("base", "")), gpr(mem.get("index", "")), vector["register"]


def mismatch_mask(code, flow):
    first, second, compare = code[:3]
    width = {"MOVOU": 16, "VMOVDQU": 32, "VMOVDQU8": 64}.get(first["op"])
    require(width is not None)
    lane = {16: "X", 32: "Y", 64: "Z"}[width]
    a, cursor, v1 = vector_load(first, first["op"], lane, width)
    b, index, v2 = vector_load(second, first["op"], lane, width)
    require(index == cursor and v1 != v2)
    for vec, load in ((v1, first), (v2, second)):
        require(flow.defs(compare["id"], "Z" + vec[1:]) == {load["id"]})
    args = argv(compare)
    if width == 64:
        # VPCMPB immediate 4 is lane-wise inequality. KTESTQ k,k sets ZF iff no lane differs.
        require(len(code) == 5 and compare["op"] == "VPCMPB" and len(args) == 4)
        require(compare["operands"][0].get("value") == 4 and set(args[1:3]) == {v1, v2})
        mask = args[-1]
        require(re.fullmatch(r"K[0-7]", mask))
        test = code[-2]
        require(test["op"] == "KTESTQ" and argv(test) == (mask, mask))
        require(flow.defs(test["id"], mask) == {compare["id"]})
        producer = compare
    else:
        require(len(code) == 6)
        movemask, test = code[3:5]
        require(
            (
                width == 16
                and compare["op"] == "PCMPEQB"
                and len(args) == 2
                or width == 32
                and compare["op"] == "VPCMPEQB"
                and len(args) == 3
            )
            and set(args[:2]) == {v1, v2}
            and re.fullmatch(lane + r"\d+", args[-1])
        )
        require(movemask["op"] == ("PMOVMSKB" if width == 16 else "VPMOVMSKB"))
        data, mask = argv(movemask)
        require(data == args[-1] and flow.defs(movemask["id"], "Z" + data[1:]) == {compare["id"]})
        gpr(mask)
        require(test["op"] == "XORL" and argv(test)[1:] == (mask,))
        require(test["operands"][0].get("value") in ({65535} if width == 16 else {-1, 4294967295}))
        require(flow.defs(test["id"], mask) == {movemask["id"]})
        producer = test
    require(code[-1]["op"] in {"JNE", "JNZ"})
    check_branch(code[-1], test, flow)
    return width, a, b, cursor, mask, producer


def prove(fn, blocks, loop, flow):
    header = loop["header"]
    code = blocks[header]["instructions"]
    require(len(code) in (5, 6))
    width, a, b, cursor, mask, producer = mismatch_mask(code, flow)
    mismatch = code[-1]

    exits = edges_of(fn, blocks, header, flow)
    require(exits.keys() == {"taken", "fallthrough"})
    latch, miss = exits["fallthrough"], exits["taken"]
    require(set(loop["blocks"]) == {header, latch} and not loop["gaps"])
    require(loop["back_edges"] == [{"from": latch, "to": header}])
    require(flow.carried(fn["id"] + "/" + latch, fn["id"] + "/" + header, cursor))
    require(len(blocks[latch]["instructions"]) == 3)
    step, cmp, repeat = blocks[latch]["instructions"]
    require(
        step["op"] == "ADDQ" and step["operands"][0].get("value") == width and argv(step)[1:] == (cursor,)
    )
    require(cmp["op"] == "CMPQ" and argv(cmp)[0] == cursor)
    limit = gpr(argv(cmp)[1])
    require(len({a, b, cursor, limit, mask}) == 5)
    check_branch(repeat, cmp, flow)
    require(repeat["op"] in {"JLE", "JNG"} and flow.defs(cmp["id"], cursor) == {step["id"]})
    back = edges_of(fn, blocks, latch, flow)
    require(back.keys() == {"taken", "fallthrough"} and back["taken"] == header)
    require(
        flow.control(mismatch["id"], fn["id"] + "/" + miss)
        or flow.control(mismatch["id"], fn["id"] + "/" + latch)
    )

    entries = loop["entries"]
    require(len(entries) == 1 and entries[0]["to"] == header and entries[0]["kind"] == "fallthrough")
    parent = entries[0]["from"]
    require(parent in blocks and len(blocks[parent]["instructions"]) >= 2)
    guard_cmp, guard = blocks[parent]["instructions"][-2:]
    require(
        guard_cmp["op"] == "CMPQ" and argv(guard_cmp) == (cursor, limit) and guard["op"] in {"JG", "JNLE"}
    )
    check_branch(guard, guard_cmp, flow)
    require(edges_of(fn, blocks, parent, flow) == {"taken": back["fallthrough"], "fallthrough": header})
    for load in code[:2]:
        require(flow.defs(load["id"], cursor) == flow.defs(guard_cmp["id"], cursor) | {step["id"]})
    require(flow.defs(cmp["id"], limit) == flow.defs(guard_cmp["id"], limit))

    # The mismatch edge must eventually add the index of the first differing byte,
    # including when a narrower tail block shares this exit.
    out = blocks[miss]["instructions"]
    require(len(out) >= 2)
    host = [guard_cmp, guard]
    if width == 64:
        require(len(out) >= 3)
        move, scan, add = out[:3]
        require(move["op"] == "KMOVQ" and argv(move)[0] == mask)
        index_src = gpr(argv(move)[1])
        require(index_src != cursor and producer["id"] in flow.defs(move["id"], mask))
        require(flow.successors(move["id"]) == {scan["id"]: "next"})
        require(scan["op"] == "TZCNTQ" and flow.defs(scan["id"], index_src) == {move["id"]})
        host.append(move)
    else:
        scan, add = out[:2]
        index_src = mask
        require(scan["op"] == "BSFL" and producer["id"] in flow.defs(scan["id"], mask))
    require(argv(scan)[0] == index_src)
    bit_index = gpr(argv(scan)[1])
    require(bit_index != cursor and add["op"] == "ADDQ" and argv(add) == (bit_index, cursor))
    require(
        flow.successors(scan["id"]) == {add["id"]: "next"} and flow.defs(add["id"], bit_index) == {scan["id"]}
    )
    require(step["id"] in flow.defs(add["id"], cursor) and flow.uses(add["id"], cursor))
    host.extend([scan, add])
    require(not any(i["gaps"] for i in (*code, step, cmp, repeat, *host)))

    footprint = [i["id"] for i in (*code, step, cmp, repeat)]
    host = [i["id"] for i in host]
    return {
        "family": "bounded-first-difference",
        "scope": "loop",
        "blocks": [header, latch],
        "instructions": footprint,
        "evidence": footprint + host,
        "subregion_id": "guarded-prefix-window",
        "facts": {"a": a, "b": b, "cursor": cursor, "last_start": limit, "source_chunk_bytes": width},
        "requirements": ["readable-complete-chunks", "retained-guard-and-replay"],
        "coverage": {
            "kind": "guarded-prefix-window",
            "entries": entries,
            "exits": loop["exits"],
            "host_instructions": host,
            "live_in": loop["live_in"],
            "live_out": loop["live_out"],
            "consumption": {
                "unit": "bytes",
                "start": cursor,
                "last_full_chunk_start": limit,
                "round_down_to": width,
                "replay": "first differing or final complete source chunk",
                "tail": "host retains guard, exact mismatch exit and short-input/tail paths",
            },
            "resume": [code[0]["id"]],
            "result_use": add["id"],
        },
    }


def recognize_regions(fn, reached, flow):
    if any(e.get("unresolved_reason") and e["kind"] != "call" for e in fn["edges"]):
        return
    blocks = {b["id"]: b for b in reached}
    for loop in fn["regions"]:
        if loop["kind"] != "loop" or len(loop["blocks"]) != 2 or not set(loop["blocks"]) <= blocks.keys():
            continue
        try:
            yield prove(fn, blocks, loop, flow)
        except UnknownShape:
            continue


def adapt_prefix(match, component, body):
    """On the retained guard's true edge skip identical chunks, then replay one for live state."""
    window = component.get("prefix_window")
    if not isinstance(window, dict) or not {"replay_label", "source_registers"} <= window.keys():
        raise ValueError("guarded-prefix-window needs prefix_window with source_registers and replay_label")
    facts, bindings = match["facts"], component["bindings"]
    names = [facts[name] for name in ("a", "b", "cursor", "last_start")]
    regs = window.get("source_registers")
    if not isinstance(regs, dict) or set(regs) != set(names):
        raise ValueError("Bind the two source bases, live cursor and last valid chunk start from the match")
    a, b, cursor, limit = [bind_value(name, {"type": "gpr"}, regs[name]) for name in names]
    replay = bind_value("replay_label", {"type": "label"}, window.get("replay_label"))
    locals_ = [value for value in bindings.values() if re.fullmatch(r"R\d+", str(value))]
    live = {register_name(r) for r in component["live_registers"]}
    if len({a, b, cursor, limit}) != 4 or {a, b, cursor, limit}.intersection(locals_):
        raise ValueError("Prefix-window source registers must be distinct from prefix block temporaries")
    if {bindings["a"], bindings["b"], bindings["n"]} & live:
        raise ValueError("Prefix-window pointer and length temporaries overwrite protected live registers")
    if cursor in live:
        raise ValueError("Prefix-window cursor is an explicit output; it cannot also be protected")
    width = facts["source_chunk_bytes"]
    # Even all-equal input must replay the last source iteration. Thus the
    # difference fits the proved nonnegative signed-offset domain; no n+width wrap.
    return "\n".join(
        (
            f"ADD {cursor}, {a}, {bindings['a']}",
            f"ADD {cursor}, {b}, {bindings['b']}",
            f"SUB {cursor}, {limit}, {bindings['n']}",
            f"AND $-{width}, {bindings['n']}, {bindings['n']}",
            body.rstrip(),
            f"AND $-{width}, {bindings['matched']}, {bindings['matched']}",
            f"ADD {bindings['matched']}, {cursor}, {cursor}",
            f"B {replay}",
        )
    )
