"""Build an evidence-addressable code property graph from the typed Plan 9 and Go ASTs."""

from collections import defaultdict, deque
from pathlib import PurePosixPath

from effects import effects
from plan9_gc_safety import annotate_gc_pointer_writes
from plan9_vnni import raw_vnni


def reverse_postorder(entry, successors):
    visited = {entry}
    order, stack = [], [(entry, iter(sorted(successors[entry])))]
    while stack:
        node, children = stack[-1]
        child = next(children, None)
        if child is None:
            order.append(node)
            stack.pop()
        elif child not in visited:
            visited.add(child)
            stack.append((child, iter(sorted(successors[child]))))
    return order[::-1]


def dominators(entry, successors, predecessors):
    """Cooper, Harvey and Kennedy immediate dominators, also used on the reverse graph."""
    order = reverse_postorder(entry, successors)
    rank = {node: i for i, node in enumerate(order)}
    parent = {entry: entry}
    changed = True
    while changed:
        changed = False
        for node in order[1:]:
            incoming = [p for p in sorted(predecessors[node]) if p in parent]
            if not incoming:
                continue
            common = incoming[0]
            for p in incoming[1:]:
                while p != common:
                    if rank[p] > rank[common]:
                        p = parent[p]
                    else:
                        common = parent[common]
            if parent.get(node) != common:
                parent[node] = common
                changed = True
    return parent


def dominates(parent, ancestor, node):
    while node in parent:
        if node == ancestor:
            return True
        if parent[node] == node:
            break
        node = parent[node]
    return False


def natural_loops(succ, pred, entry):
    parent = dominators(entry, succ, pred)
    loops = {}
    for source in parent:
        for header in sorted(succ[source]):
            if not dominates(parent, header, source):
                continue
            body, back = loops.setdefault(header, ({header}, set()))
            back.add((source, header))
            pending = [source]
            while pending:
                node = pending.pop()
                if node not in body:
                    body.add(node)
                    pending.extend(p for p in pred[node] if p in parent)
    return loops


def liveness(blocks, order, succ):
    uses, defs = {}, {}
    for name in order:
        use, define = set(), set()
        for ins in blocks[name]["instructions"]:
            use.update(set(ins["reads"]) - define)
            define.update(ins["writes"])
        uses[name], defs[name] = use, define
    live_in = {b: set() for b in order}
    live_out = {b: set() for b in order}
    changed = True
    while changed:
        changed = False
        for b in reversed(order):
            after = set().union(*(live_in[s] for s in succ[b] if s in live_in))
            before = uses[b] | (after - defs[b])
            if before != live_in[b] or after != live_out[b]:
                changed = True
                live_in[b], live_out[b] = before, after
    return live_in, live_out


def reaching(function, order, blocks, pred, succ, edges, loops):
    names = sorted({v for b in order for i in blocks[b]["instructions"] for v in i["reads"] + i["writes"]})
    if any(i["gaps"] for b in order for i in blocks[b]["instructions"]):
        # Unknown arithmetic, opaque control and calls can define/use any live unit.
        for b in order:
            for ins in blocks[b]["instructions"]:
                if ins["gaps"]:
                    ins["reads"] = sorted(set(names) | set(ins["reads"]))
                    ins["writes"] = sorted(set(names) | set(ins["writes"]))
    # One sparse memory sequence token conservatively orders possibly aliasing
    # accesses. Each access links to reaching accesses instead of expanding all pairs.
    initial = {v: frozenset([function["id"]]) for v in [*names, "@memory"]}
    outgoing = {}

    def merged(b):
        result = dict(initial) if b == function["entry"] else {}
        for p in sorted(pred[b]):
            for v, values in outgoing.get(p, {}).items():
                result[v] = result.get(v, frozenset()) | values
        return result

    def updated(ins, state):
        for v in ins["writes"]:
            state[v] = frozenset([ins["id"]])
        if ins["memory"] or ins["gaps"]:
            state["@memory"] = frozenset([ins["id"]])

    queued = set(order)
    pending = deque(order)
    while pending:
        b = pending.popleft()
        queued.remove(b)
        state = merged(b)
        for ins in blocks[b]["instructions"]:
            updated(ins, state)
        if outgoing.get(b) != state:
            outgoing[b] = state
            for child in sorted(succ[b]):
                if child not in queued:
                    queued.add(child)
                    pending.append(child)
    # Incoming values contributed over each back edge can be loop carried.
    # A value inherited unchanged from the region entry is loop invariant.
    owners = {i["id"]: b for b in order for i in blocks[b]["instructions"]}
    carried = {}
    for header, (body, back) in loops.items():
        carried[header] = {
            v
            for tail, _ in back
            for v, defs in outgoing[tail].items()
            if any(owners.get(d) in body for d in defs)
        }
    for b in order:
        state = merged(b)
        for ins in blocks[b]["instructions"]:
            keys = ins["reads"]
            if ins["memory"] or ins["gaps"]:
                keys = [*keys, "@memory"]
            for k in keys:
                for d in sorted(state.get(k, ())):
                    edges.append(
                        {
                            "kind": "may_alias" if k == "@memory" else "reaching_def",
                            "from": d,
                            "to": ins["id"],
                            "value": k,
                        }
                    )
            updated(ins, state)
    return carried


def control_edges(function, blocks, succ, pred, order, graph):
    # Use an artificial exit for all terminal/unknown transfers. An endless
    # SCC with no path to it has no computable exit-relative postdominator.
    end = "@exit"
    successors = defaultdict(set, {k: set(v) for k, v in succ.items()})
    predecessors = defaultdict(set, {k: set(v) for k, v in pred.items()})
    for e in function["edges"]:
        if not e.get("to") and e["kind"] != "call" and e["from"] in order:
            successors[e["from"]].add(end)
            predecessors[end].add(e["from"])
    post = dominators(end, predecessors, successors)
    for b in sorted(order):
        if len(successors[b]) < 2 or b not in post:
            continue
        branch = blocks[b]["instructions"][-1]["id"]
        for child in sorted(successors[b]):
            runner = child
            while runner in post and runner != post[b] and runner != end:
                graph.append(
                    {
                        "kind": "control_dependency",
                        "from": branch,
                        "to": function["id"] + "/" + runner,
                        "via": child,
                    }
                )
                if runner == post[runner]:
                    break
                runner = post[runner]


def region(
    function,
    blocks,
    kind,
    members,
    suffix,
    live_in,
    live_out,
    incoming,
    outgoing,
    carried=(),
    header=None,
    back=(),
):
    es = [e for b in sorted(members) for e in outgoing[b]]
    enters = [e for b in sorted(members) for e in incoming[b] if e["from"] not in members]
    if function["entry"] in members:
        enters.insert(0, {"kind": "entry", "from": None, "to": function["entry"]})
    exits = [e for e in es if e["from"] in members and e.get("to") not in members]
    code = [i for name in sorted(members) for i in blocks[name]["instructions"]]
    memory = [{"instruction": i["id"], **m} for i in code for m in i["memory"]]
    gaps = [{"instruction": i["id"], "reason": g} for i in code for g in i["gaps"]]
    gaps.extend(
        {"block": e["from"], "line": e["line"], "reason": e["unresolved_reason"]}
        for e in es
        if e["from"] in members and e.get("unresolved_reason")
    )
    # Symbolic memory operands retain units and address expressions. End points
    # at runtime require host range/alias evidence before a rewrite is legal.
    return {
        "id": function["id"] + "/" + suffix,
        "kind": kind,
        "blocks": sorted(members),
        "instructions": [i["id"] for i in code],
        "entries": enters,
        "exits": exits,
        "live_in": sorted(set().union(*(live_in[e["to"]] for e in enters))),
        "live_out": sorted(set().union(*(live_out[e["from"]] for e in exits))),
        "loop_carried": sorted(carried),
        "memory": memory,
        "gaps": gaps,
        "header": header,
        "back_edges": [{"from": s, "to": h} for s, h in sorted(back)],
        "predicates": [i["id"] for i in code if i.get("flow") in {"taken", "conditional"}],
        "source": {
            "file": function["file"],
            "first_line": min(i["line"] for i in code),
            "last_line": max(i["line"] for i in code),
        },
    }


def decode_vex_bytes(function):
    """Resolve a known encoded instruction while keeping every source directive as evidence."""
    if function["goarch"] != "amd64":
        return
    if any(e.get("unresolved_reason") not in (None, "opaque-control-flow") for e in function["edges"]):
        return  # Unknown transfers may enter the middle of an encoded sequence.
    blocks = function["blocks"]
    by_source = defaultdict(list)
    targets = {e["to"] for e in function["edges"] if e.get("to")}
    for e in function["edges"]:
        by_source[e["from"]].append(e)
    normalized = []
    new_edges = []
    i = 0
    while i < len(blocks):
        first = blocks[i]
        normalized.append(first)
        parts = [first["instructions"][-1]]
        decoded = None
        j = i
        if parts[0]["op"] in {"BYTE", "LONG"}:
            # Each raw directive is a CFG terminator, so a later unlabelled byte
            # block must contain exactly one instruction to belong to this encoding.
            for j in range(i + 1, min(i + 5, len(blocks))):
                child = blocks[j]
                if child["labels"] or child["id"] in targets or len(child["instructions"]) != 1:
                    break
                raw = child["instructions"][0]
                if raw["op"] not in {"BYTE", "LONG"}:
                    break
                parts.append(raw)
                decoded = raw_vnni(parts)
                if decoded:
                    break
        if not decoded:
            new_edges.extend(by_source[first["id"]])
            i += 1
            continue
        original = parts[0]
        instruction = {
            **original,
            **decoded,
            "operands": [{"raw": s, "kind": "register", "register": s} for s in decoded["args"]],
            "text": decoded["op"] + " " + ", ".join(decoded["args"]),
            "encoding_evidence": parts,
        }
        first["instructions"][-1] = instruction
        first["end_line"] = blocks[j]["end_line"]
        continuation = {"kind": "next", "from": first["id"], "to": "", "line": original["line"]}
        if j + 1 < len(blocks):
            continuation.update(to=blocks[j + 1]["id"], target_line=blocks[j + 1]["start_line"])
        else:
            continuation["unresolved_reason"] = "no-in-function-successor"
        new_edges.append(continuation)
        i = j + 1
    function["blocks"], function["edges"] = normalized, new_edges


def build_function(function, graph, inactive):
    decode_vex_bytes(function)
    nodes, edges = graph["nodes"], graph["edges"]
    base = function["id"]
    nodes.append({"id": base, "kind": "asm_text", "file": function["file"], "line": function["line"]})
    blocks = {b["id"]: b for b in function["blocks"]}
    succ, pred = defaultdict(set), defaultdict(set)
    by_source, incoming = defaultdict(list), defaultdict(list)
    for e in function["edges"]:
        by_source[e["from"]].append(e)
        if e.get("to"):
            incoming[e["to"]].append(e)
            succ[e["from"]].add(e["to"])
            pred[e["to"]].add(e["from"])
            edges.append(
                {
                    "kind": "cfg",
                    "from": base + "/" + e["from"],
                    "to": base + "/" + e["to"],
                    "transfer": e["kind"],
                }
            )
    order = [] if inactive else reverse_postorder(function["entry"], succ)
    reached = set(order)
    function["reachable_blocks"] = sorted(reached)
    for name, b in blocks.items():
        bid = base + "/" + name
        b["reachable"] = name in reached
        nodes.append({"id": bid, "kind": "basic_block", "labels": b["labels"]})
        edges.append({"kind": "contains", "from": base, "to": bid})
        for n, label in enumerate(b["labels"]):
            lid = f"{bid}/label{n}"
            nodes.append({"kind": "label", "id": lid, "name": label})
            edges.append({"kind": "contains", "from": bid, "to": lid})
        for pos, ins in enumerate(b["instructions"]):
            if "operands" not in ins or "id" not in ins:
                raise ValueError("extractor has no typed assembly AST; rebuild the current plan9-cfg helper")
            is_last = pos + 1 == len(b["instructions"])
            flow = by_source[name][0]["kind"] if is_last and by_source[name] else ""
            ins["flow"] = flow
            effects(ins, function["goarch"], flow)
            for part in ins.get("encoding_evidence", []):
                raw_id = part["id"] + "/encoding"
                nodes.append(
                    {
                        "id": raw_id,
                        "kind": "encoding",
                        "file": function["file"],
                        "line": part["line"],
                        "column": part["column"],
                        "op": part["op"],
                        "args": part["args"],
                    }
                )
                edges.append({"kind": "encoded_by", "from": ins["id"], "to": raw_id})
            nodes.append(
                {
                    "kind": "instruction",
                    "id": ins["id"],
                    "file": function["file"],
                    "line": ins["line"],
                    "column": ins["column"],
                    "op": ins["op"],
                }
            )
            edges.append({"kind": "contains", "from": bid, "to": ins["id"]})
            if pos:
                edges.append(
                    {"kind": "cfg_instruction", "from": b["instructions"][pos - 1]["id"], "to": ins["id"]}
                )
            for idx, operand in enumerate(ins["operands"]):
                oid = f"{ins['id']}/o{idx}"
                nodes.append({"kind": "operand", "id": oid, "syntax": operand})
                edges.append({"kind": "contains", "from": ins["id"], "to": oid, "ordinal": idx})
                for m in ins["memory"]:
                    if m["operand"] == idx:
                        edges.append(
                            {
                                "kind": "memory_access",
                                "from": ins["id"],
                                "to": oid,
                                "access": m["access"],
                                "width_bits": m["width_bits"],
                            }
                        )
    function["regions"] = []
    if not order:
        return
    for e in function["edges"]:
        if e.get("to"):
            edges.append(
                {
                    "kind": "cfg_instruction",
                    "from": blocks[e["from"]]["instructions"][-1]["id"],
                    "to": blocks[e["to"]]["instructions"][0]["id"],
                    "transfer": e["kind"],
                }
            )
    loops = natural_loops(succ, pred, function["entry"])
    carried = reaching(function, order, blocks, pred, succ, edges, loops)
    live_in, live_out = liveness(blocks, order, succ)
    control_edges(function, blocks, succ, pred, reached, edges)
    regions = function["regions"]
    regions.append(
        region(function, blocks, "function", reached, "body", live_in, live_out, incoming, by_source)
    )
    for header, (body, back) in sorted(loops.items()):
        r = region(
            function,
            blocks,
            "loop",
            body,
            "loop-" + header,
            live_in,
            live_out,
            incoming,
            by_source,
            carried[header] & (live_in[header] | {"@memory"}),
            header,
            back,
        )
        latches = {source for source, _ in back}
        r["loop_domain"] = {
            "latches": sorted(latches),
            "conditions": [blocks[name]["instructions"][-1]["id"] for name in sorted(latches | {header})],
            "induction_updates": [
                i["id"]
                for b in sorted(body)
                for i in blocks[b]["instructions"]
                if set(i["writes"]) & set(r["loop_carried"])
                and i["op"].startswith(("INC", "DEC", "ADD", "SUB", "LEA", "LOOP"))
            ],
            "exit_paths": [
                {"from": e["from"], "to": e.get("to"), "kind": e["kind"], "at_latch": e["from"] in latches}
                for e in r["exits"]
            ],
            "continuations_to_check_for_tail": sorted({e["to"] for e in r["exits"] if e.get("to")}),
        }
        regions.append(r)
        for tail, head in sorted(back):
            for value in r["loop_carried"]:
                edges.append(
                    {
                        "kind": "loop_carried",
                        "from": base + "/" + tail,
                        "to": base + "/" + head,
                        "value": value,
                    }
                )
    for b in order:
        regions.append(
            region(function, blocks, "block", {b}, "region-" + b, live_in, live_out, incoming, by_source)
        )


def connect_calls(graph):
    functions = graph["functions"]
    index = defaultdict(list)
    for f in functions:
        if f["reachable_blocks"]:
            key = (f["goarch"], str(PurePosixPath(f["file"]).parent), f["name"], f["symbol"].get("abi", ""))
            index[key].append(f)
    for f in functions:
        blocks = {b["id"]: b for b in f["blocks"]}
        for e in f["edges"]:
            if e.get("target_kind") != "symbol" or e["from"] not in f["reachable_blocks"]:
                continue
            ins = blocks[e["from"]]["instructions"][-1]
            target = ins["operands"][-1].get("symbol", {})
            dirname = str(PurePosixPath(f["file"]).parent)
            if target.get("package"):
                # Only link scope-qualified references with a known module path.
                module = graph.get("module", "")
                package = target["package"].replace("∕", "/")
                if not module or (package != module and not package.startswith(module + "/")):
                    continue
                dirname = package[len(module) :].strip("/") or "."
            key = (f["goarch"], dirname, target.get("name", ""), target.get("abi", ""))
            candidates = [
                c
                for c in index[key]
                if bool(c["symbol"].get("static")) == bool(target.get("static"))
                and (not target.get("static") or c["file"] == f["file"])
            ]
            if len(candidates) != 1 or target.get("offset"):
                ins["call_resolution"] = "ambiguous-or-external"
                continue
            callee = candidates[0]
            ins["callee"] = callee["id"]
            graph["edges"].append(
                {
                    "kind": "direct_call" if e["kind"] == "call" else "direct_transfer",
                    "from": ins["id"],
                    "to": callee["id"],
                }
            )
            if e["kind"] == "call":
                continuations = [
                    blocks[n["to"]]["instructions"][0]["id"]
                    for n in f["edges"]
                    if n["from"] == e["from"] and n["kind"] == "next" and n.get("to")
                ]
                for ret in callee["edges"]:
                    if ret["kind"] != "return" or ret["from"] not in callee["reachable_blocks"]:
                        continue
                    retblock = next(b for b in callee["blocks"] if b["id"] == ret["from"])
                    for nxt in continuations:
                        graph["edges"].append(
                            {
                                "kind": "returns_to",
                                "from": retblock["instructions"][-1]["id"],
                                "to": nxt,
                                "callsite": ins["id"],
                            }
                        )
            # Keep the call boundary observable even for a known helper.
            scope = callee["regions"][0]
            ins["callee_summary"] = {
                "inputs": scope["live_in"],
                "outputs": sorted(
                    {
                        v
                        for b in callee["blocks"]
                        if b["reachable"]
                        for i in b["instructions"]
                        for v in i["writes"]
                    }
                ),
                "memory": [m["instruction"] for m in scope["memory"]],
                "gaps": scope["gaps"],
            }


def build_cpg(cfg):
    hosts = cfg.pop("go_host_facts")
    graph = {
        **cfg,
        "schema_version": 1,
        "nodes": [],
        "edges": [],
        "go_hosts": hosts["functions"],
        "go_source_sha256": hosts["source_sha256"],
        "host_diagnostics": hosts["diagnostics"],
    }
    inactive = set(hosts.get("inactive_assembly", []))
    for f in graph["functions"]:
        build_function(f, graph, f["id"] in inactive)
    connect_calls(graph)
    for host in graph["go_hosts"]:
        graph["nodes"].append(
            {"kind": "go_function", "id": host["id"], "file": host["file"], "line": host["line"]}
        )
        for target in host.get("assembly", []):
            graph["edges"].append({"kind": "go_declaration", "from": host["id"], "to": target})
        for call in host.get("calls", []):
            cid = f"{host['id']}/call/{call['line']}/{call['column']}"
            graph["nodes"].append({"kind": "go_call", "id": cid, **call})
            graph["edges"].extend(
                (
                    {"kind": "contains", "from": host["id"], "to": cid},
                    {"kind": "direct_call", "from": cid, "to": call["target"]},
                )
            )
            for index, guard in enumerate(call.get("lexical_guards", [])):
                gid = f"{cid}/condition/{guard['line']}/{index}"
                graph["nodes"].append({"kind": "go_condition", "id": gid, **guard})
                graph["edges"].append({"kind": "control_dependency", "from": gid, "to": cid})
    annotate_gc_pointer_writes(graph)
    graph["cpg_status"] = (
        "partial"
        if (
            cfg["status"] == "partial"
            or hosts["diagnostics"]
            or any(
                i["gaps"]
                for f in graph["functions"]
                for b in f["blocks"]
                if b["reachable"]
                for i in b["instructions"]
            )
        )
        else "complete"
    )
    return graph
