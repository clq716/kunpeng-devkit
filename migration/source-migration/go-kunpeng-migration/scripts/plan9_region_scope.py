"""Find reachable Plan 9 blocks, cycles and direct symbol boundaries."""

from collections import defaultdict, deque
from pathlib import PurePosixPath
import re


# TEXT IDs use the tight symbol spelling; CFG operands preserve spaces between tokens.
SYMBOL = re.compile(r"(·?)(\w+)[ \t]*(<[ \t]*(ABI0|ABIInternal)?[ \t]*>)?[ \t]*\([ \t]*SB[ \t]*\)")
ARCHITECTURES = {"amd64", "arm64"}


def records(value, label):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"Expected a list of {label} objects")
    return value


def unique_index(items, label):
    result = {}
    for item in items:
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in result:
            raise ValueError(f"Missing or duplicate {label} ID: {identifier}")
        result[identifier] = item
    return result


def strongly_connected_components(nodes, edges):
    """Return SCCs ordered by their first member in the supplied node order."""
    successors = {node: [] for node in nodes}
    predecessors = {node: [] for node in successors}
    for source, target in edges:
        successors[source].append(target)
        predecessors[target].append(source)

    seen = set()
    finished = []
    for node in successors:
        if node in seen:
            continue
        seen.add(node)
        stack = [(node, iter(successors[node]))]
        while stack:
            current, children = stack[-1]
            try:
                child = next(children)
            except StopIteration:
                finished.append(current)
                stack.pop()
                continue
            if child not in seen:
                seen.add(child)
                stack.append((child, iter(successors[child])))

    group = {}
    for node in reversed(finished):
        if node in group:
            continue
        group[node] = node
        pending = [node]
        while pending:
            for predecessor in predecessors[pending.pop()]:
                if predecessor not in group:
                    group[predecessor] = node
                    pending.append(predecessor)
    ordered = defaultdict(list)
    for node in successors:
        ordered[group[node]].append(node)
    return list(ordered.values())


def known_successor(edge):
    return edge.get("to") if not edge.get("unresolved_reason") else None


def cycle_boundaries(entry, body, edges, diagnostics):
    entries, exits, gaps = [], [], list(diagnostics)
    if entry in body:
        entries.append({"from": None, "to": entry, "kind": "entry"})
    for edge in edges:
        source, target = edge["from"], known_successor(edge)
        if source not in body and target in body:
            entries.append(edge)
        if source in body and target not in body and edge["kind"] != "call":
            exits.append(edge)
        if edge.get("unresolved_reason") and (
                source in body or edge.get("to") in body
                or (edge["kind"] in {"jump", "taken", "unresolved"} and edge.get("target_kind") != "symbol")):
            gaps.append(edge)
    return {"entries": entries, "exits": exits, "gaps": gaps}


def natural_loops(entry, block_ids, edges, diagnostics=()):
    """Group back edges to each dominator header, using known local edges."""
    predecessors = defaultdict(set)
    local_edges = []
    roots = {entry}
    for edge in edges:
        target = known_successor(edge)
        if not target:
            continue
        if edge["kind"] == "call":
            roots.add(target)
        else:
            predecessors[target].add(edge["from"])
            local_edges.append(edge)
    bits = {block: 1 << pos for pos, block in enumerate(block_ids)}
    all_blocks = (1 << len(block_ids)) - 1
    dominators = dict.fromkeys(block_ids, all_blocks)
    for root in roots:
        dominators[root] = bits[root]
    changed = True
    while changed:
        changed = False
        for block in block_ids:
            if block in roots:
                continue
            common = all_blocks
            for ancestor in predecessors[block]:
                common &= dominators[ancestor]
            updated = common | bits[block]
            if updated != dominators[block]:
                dominators[block] = updated
                changed = True

    loops = {}
    back_edges = defaultdict(list)
    for edge in local_edges:
        source, header = edge["from"], edge["to"]
        if not dominators[source] & bits[header]:
            continue
        back_edges[header].append(edge)
        body = loops.setdefault(header, {header})
        pending = [source]
        while pending:
            block = pending.pop()
            if block not in body:
                body.add(block)
                pending.extend(predecessors[block])
    ordered = sorted(loops, key=lambda header: (len(loops[header]), bits[header]))
    result = []
    for header in ordered:
        body = loops[header]
        parent = next((f"loop:{outer}" for outer in ordered if body < loops[outer]), None)
        result.append({
            "id": f"loop:{header}",
            "header": header,
            "blocks": [block for block in block_ids if block in body],
            "back_edges": back_edges[header],
            "parent": parent,
            **cycle_boundaries(entry, body, edges, diagnostics),
        })
    return result


def cycle_components(entry, block_ids, edges, loops, diagnostics):
    local = [(edge["from"], edge["to"]) for edge in edges
             if known_successor(edge) and edge["kind"] != "call"]
    natural_back_edges = [edge for loop in loops for edge in loop["back_edges"]]
    removed = {(edge["from"], edge["to"]) for edge in natural_back_edges}
    graphs = [("scc", local)]
    if removed:
        graphs.append(("residual", [pair for pair in local if pair not in removed]))
    result = {}
    for kind, graph in graphs:
        self_edges = {source for source, target in graph if source == target}
        for blocks in strongly_connected_components(block_ids, graph):
            if len(blocks) == 1 and blocks[0] not in self_edges:
                continue
            body = frozenset(blocks)
            if body in result:
                result[body]["residual"] = True
                continue
            result[body] = {
                "id": f"{kind}:{blocks[0]}",
                "kind": kind,
                "blocks": blocks,
                "back_edges": [edge for edge in natural_back_edges if edge["from"] in body and edge["to"] in body],
                "residual": kind == "residual" or not removed,
                **cycle_boundaries(entry, body, edges, diagnostics),
            }
    return list(result.values())


def function_scope(function, diagnostics):
    identifier = function["id"]
    blocks = unique_index(records(function.get("blocks"), "block"), "block")
    entry = function.get("entry")
    if not isinstance(entry, str) or entry not in blocks:
        raise ValueError(f"Invalid entry for {identifier}")
    outgoing = defaultdict(list)
    edges = records(function.get("edges"), "edge")
    for edge in edges:
        source, target, kind = edge.get("from"), edge.get("to"), edge.get("kind")
        if (not isinstance(source, str) or source not in blocks or
                (target is not None and (not isinstance(target, str) or (target and target not in blocks))) or
                not isinstance(kind, str) or not kind):
            raise ValueError(f"Invalid CFG edge for {identifier}")
        outgoing[source].append(edge)

    reachable = {entry}
    pending = [entry]
    while pending:
        for edge in outgoing[pending.pop()]:
            successor = known_successor(edge)
            if successor and successor not in reachable:
                reachable.add(successor)
                pending.append(successor)

    block_ids = [block for block in blocks if block in reachable]
    reachable_edges = [edge for edge in edges if edge["from"] in reachable]
    loops = natural_loops(entry, block_ids, reachable_edges, diagnostics)
    return {
        "id": identifier,
        "file": function.get("file"),
        "goarch": function.get("goarch"),
        "entry": entry,
        "reachable_blocks": block_ids,
        "blocks": [blocks[block] for block in block_ids],
        "edges": reachable_edges,
        "exits": [edge for edge in reachable_edges if not edge.get("to")],
        "loop_hints": loops,
        "cycle_components": cycle_components(entry, block_ids, reachable_edges, loops, diagnostics),
        "gaps": diagnostics + [edge for edge in reachable_edges if edge.get("unresolved_reason")],
    }


def package_dir(file):
    if not isinstance(file, str) or not file:
        return None
    path = PurePosixPath(file)
    if path.as_posix() != file or ".." in path.parts or path.suffix != ".s":
        return None
    return str(path.parent)


def symbol_key(function, symbol):
    """Only infer Go package-local names and the assembler's file-static names."""
    file, arch = function.get("file"), function.get("goarch")
    directory = package_dir(file)
    match = SYMBOL.fullmatch(symbol) if isinstance(symbol, str) else None
    if not match or directory is None or not isinstance(arch, str) or arch not in ARCHITECTURES:
        return None
    local, name, mode, abi = match.groups()
    if mode and abi is None:
        # A leading middle dot still qualifies a file-static symbol's name.
        return (arch, "file", file, local + name, "ABI0")
    if local:
        return (arch, "package", directory, name, abi or "ABI0")
    return None


def direct_symbol_index(functions):
    symbols = defaultdict(list)
    for function in functions.values():
        prefix = f"{function.get('goarch')}:{function.get('file')}:"
        if function["id"].startswith(prefix):
            key = symbol_key(function, function["id"][len(prefix):])
            if key is not None:
                symbols[key].append(function["id"])
    return symbols


def incomplete_namespaces(diagnostics):
    namespaces = set()
    for file, items in diagnostics.items():
        directory = package_dir(file)
        if directory is not None and any(item.get("kind") != "orphan-statement" for item in items):
            namespaces.update((("file", file), ("package", directory)))
    return namespaces


def resolve_symbol(function, edge, symbols, incomplete):
    if edge.get("unresolved_reason"):
        return {"unresolved_reason": edge["unresolved_reason"]}
    key = symbol_key(function, edge.get("target"))
    if key is None:
        return {"unresolved_reason": "unsupported-symbol"}
    candidates = symbols.get(key, [])
    if len(candidates) > 1:
        return {"unresolved_reason": "ambiguous-symbol"}
    if (key[1], key[2]) in incomplete:
        return {"unresolved_reason": "incomplete-symbol-scope"}
    if not candidates:
        return {"unresolved_reason": "unknown-symbol"}
    return {"to_function": candidates[0]}


def trace_scope(cfg, function_id, *, follow_direct=False):
    """Trace known edges from one exact TEXT ID, optionally following direct symbols."""
    if not isinstance(cfg, dict):
        raise ValueError("Expected a CFG object")
    functions = unique_index(records(cfg.get("functions"), "CFG function"), "CFG function")
    if not isinstance(function_id, str) or function_id not in functions:
        raise ValueError(f"Unknown CFG function ID: {function_id}")
    diagnostics = defaultdict(list)
    for item in records(cfg.get("diagnostics", []), "diagnostic"):
        diagnostics[item.get("file")].append(item)
    if follow_direct:
        symbols = direct_symbol_index(functions)
        incomplete = incomplete_namespaces(diagnostics)

    scopes = []
    direct_edges = []
    seen = {function_id}
    pending = deque([function_id])
    while pending:
        function = functions[pending.popleft()]
        scope = function_scope(function, diagnostics[function.get("file")])
        scopes.append(scope)
        for edge in scope["edges"]:
            if edge.get("target_kind") != "symbol":
                continue
            link = {
                "from_function": function["id"],
                "from_block": edge["from"],
                "kind": edge["kind"],
                "line": edge.get("line"),
                "target": edge.get("target"),
            }
            if follow_direct:
                link.update(resolve_symbol(function, edge, symbols, incomplete))
                callee = link.get("to_function")
                if callee and callee not in seen:
                    seen.add(callee)
                    pending.append(callee)
                if "unresolved_reason" in link:
                    scope["gaps"].append(link)
            else:
                link["unresolved_reason"] = "direct-follow-disabled"
            direct_edges.append(link)
    return {"roots": [function_id], "functions": scopes, "direct_edges": direct_edges}
