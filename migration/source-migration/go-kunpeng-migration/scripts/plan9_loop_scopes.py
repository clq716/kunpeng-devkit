"""Identify independent local computations and their enclosing work loops in one pinned CFG."""

from collections import defaultdict

from plan9_block_facts import instruction
from plan9_indexed_reads import indexed_read, scatter_address
from plan9_region_discovery import discover_regions
from plan9_workspace import WorkspaceError


def local_regions(cfg, scope, declared):
    """Keep both detected and explicitly reviewed local identities."""
    blocks_by_line = defaultdict(set)
    for block in scope["blocks"]:
        for item in block["instructions"]:
            blocks_by_line[item["line"]].add(block["id"])
    found = {}
    for proposal in discover_regions(cfg, {"functions": [scope]})["proposals"]:
        facts = proposal["evidence"]
        found[proposal["id"]] = {
            "region_id": proposal["id"], "blocks": sorted({item["block"] for item in facts}),
            "source_lines": sorted({item["line"] for item in facts}),
        }
    for region in declared:
        lines = region["source_lines"]
        blocks = set().union(*(blocks_by_line[line] for line in lines))
        if blocks and all(blocks_by_line[line] for line in lines):
            key = region["region_id"]
            existing = found.get(key, {})
            found[key] = {"region_id": key, "blocks": sorted(blocks.union(existing.get("blocks", []))),
                          "source_lines": sorted(set(lines).union(existing.get("source_lines", [])))}
    return list(found.values())


def scope_effects(scope):
    effects, reads, writes, computations = defaultdict(list), defaultdict(set), defaultdict(list), defaultdict(list)
    for block in scope["blocks"]:
        key = block["id"]
        fragment = []
        for ordinal, item in enumerate(block["instructions"]):
            fact = instruction(item, ordinal, scope["goarch"])
            position = {"block": key, "line": item["line"], "instruction_index": ordinal}
            # Lane addresses and masks still require a reviewed contract. The destination
            # alone suffices to preserve an enclosing loop with a real output effect.
            masked_dest = scatter_address(item) if scope["goarch"] == "amd64" else None
            if masked_dest:
                effects[key].append({**position, "kind": "write", "address": masked_dest, "masked": True})
            for access in fact["memory_effects"]:
                if access["kind"] == "write" and access["address"]["base"] not in {"SP", "pseudo-SP"}:
                    effects[key].append({**position, "kind": "write", "address": access["address"]["expression"]})
            used = {row["register"] for row in fact["register_reads"]}
            defined = {row["register"] for row in fact["register_writes"]}
            reads[key].update(used)
            for register in sorted(used & defined):
                writes[key].append({**position, "kind": "progress", "register": register})
            # A local alternative can compute data for its host without committing the outer result.
            if defined and not masked_dest and not any(access["kind"] == "write" for access in fact["memory_effects"]):
                fragment.append(item["line"])
            elif fragment:
                computations[key].append(fragment)
                fragment = []
        if fragment:
            computations[key].append(fragment)
    for edge in scope["edges"]:
        if edge["kind"] == "call":
            effects[edge["from"]].append({"block": edge["from"], "line": edge["line"], "kind": "call",
                                          "target": edge.get("target") or edge.get("to")})
    return effects, reads, writes, computations


def reviewed_scope(scope, loop, review):
    """Check explicitly nominated state updates and local ranges against reachable loop instructions."""
    blocks = {block["id"]: block["instructions"] for block in scope["blocks"] if block["id"] in loop["blocks"]}
    effects = []
    for item in review["effects"]:
        block, line, kind = item.get("block"), item.get("line"), item.get("kind")
        if not isinstance(block, str) or type(line) is not int:
            raise WorkspaceError("Identify a reviewed loop effect by its CFG block and source line")
        instructions = blocks.get(block, [])
        matches = [(idx, code) for idx, code in enumerate(instructions) if code["line"] == line
                   and ("instruction_index" not in item or item["instruction_index"] == idx)]
        if len(matches) != 1 or kind not in {"write", "call", "progress"}:
            raise WorkspaceError("Bind each reviewed effect to one instruction in the nominated CFG loop")
        idx, code = matches[0]
        fact = instruction(code, idx, scope["goarch"])
        allowed = {"write": any(access["kind"] == "write" for access in fact["memory_effects"]),
                   "call": any(edge["kind"] == "call" and edge.get("line") == line and edge["from"] == block
                               for edge in scope["edges"]),
                   "progress": bool(fact["register_writes"])}
        if not allowed[kind] and (kind == "call" or fact["status"] != "unknown"):
            raise WorkspaceError(f"Known source instruction contradicts reviewed {kind} at {block}:{line}")
        effects.append({"block": block, "line": line, "instruction_index": idx, "kind": kind,
                        "source": code["text"], "reviewed": True})
    children = []
    loop_lines = {ins["line"] for items in blocks.values() for ins in items}
    for item in review["children"]:
        positions = set(item["source_lines"])
        child_blocks = [key for key, items in blocks.items() if any(ins["line"] in positions for ins in items)]
        if not positions < loop_lines:
            raise WorkspaceError("Local candidate lines must be strictly inside the reviewed loop")
        children.append({"region_id": item["region_id"], "source_lines": sorted(positions), "blocks": child_blocks})
    return children, effects


def loop_candidates(cfg, scope, declared=(), contracts=()):
    """Static proposals. Effects and unresolved exits still need a reviewed host/continuation contract."""
    if not contracts and (scope["goarch"] != "amd64" or not (scope["cycle_components"] or scope["loop_hints"])):
        return []
    local = local_regions(cfg, scope, declared)
    effects, reads, writes, computations = scope_effects(scope)
    block_lines = {block["id"]: {item["line"] for item in block["instructions"]} for block in scope["blocks"]}
    # An irreducible cycle has no unique header. Preserve all its entry edges for model review.
    cycles = {frozenset(loop["blocks"]): loop for loop in scope["loop_hints"]}
    for component in scope["cycle_components"]:
        cycles.setdefault(frozenset(component["blocks"]), component)
    reviews = {row["loop_id"]: row for row in contracts}
    unknown = set(reviews) - {loop["id"] for loop in cycles.values()}
    if unknown:
        raise WorkspaceError("Unknown or duplicate-body CFG loop for nomination: " + ", ".join(sorted(unknown)))

    candidates = []
    for body, loop in sorted(cycles.items(), key=lambda item: (len(item[0]), item[1]["id"])):
        lines = set().union(*(block_lines[key] for key in body))
        children = [row for row in local if set(row["blocks"]) <= body and set(row["source_lines"]) < lines]
        work = [effect for key in loop["blocks"] for effect in effects[key]]
        review = reviews.get(loop["id"])
        if review:
            extra, reviewed = reviewed_scope(scope, loop, review)
            for row in extra:
                prior = next((child for child in children if child["region_id"] == row["region_id"]), None)
                if prior and set(prior["source_lines"]) != set(row["source_lines"]):
                    raise WorkspaceError("A reviewed local ID must keep the detected computation's source scope")
                if not prior:
                    children.append(row)
            sites = {(row["block"], row["line"], row["kind"]) for row in work}
            work.extend(row for row in reviewed if (row["block"], row["line"], row["kind"]) not in sites)
        if not work:
            # A register-only loop may publish accumulated state or progress at its exit.
            # The caller still has to demonstrate which returned state these registers represent.
            live = set().union(*(reads[edge["to"]] for edge in loop["exits"] if edge.get("to")))
            work = [row for key in loop["blocks"] for row in writes[key] if row["register"] in live]
            if any(body <= set(row["blocks"]) and all(effect["line"] in row["source_lines"] for effect in work)
                   for row in local):
                continue
        if not work:
            continue
        children = [child for child in children if any(row["line"] not in child["source_lines"] for row in work)]
        if review and {item["region_id"] for item in review["children"]} - {item["region_id"] for item in children}:
            raise WorkspaceError("The reviewed complete loop needs an effect beyond each nominated local alternative")
        if not children and scope["goarch"] == "amd64":
            # If a compound lookup/packing region contains the loop's only store,
            # the independently measurable inner scope is the gather itself. Its
            # identity cannot replace the compound region, which also owns the store.
            for block in scope["blocks"]:
                if block["id"] not in body:
                    continue
                lookup = [ins["line"] for ins in block["instructions"] if indexed_read(ins)]
                if lookup and any(effect["line"] not in lookup for effect in work):
                    children.append({"region_id": "vector-indexed-read:" + block["id"], "blocks": [block["id"]],
                                     "source_lines": sorted(set(lookup)), "isa": "sve"})
        if not children:
            # Without a catalogue hit, use a contiguous compute slice with real source evidence.
            fragments = [(key, fragment) for key in loop["blocks"] for fragment in computations[key]
                         if any(row["line"] not in fragment for row in work)]
            if fragments:
                key, fragment = max(fragments, key=lambda pair: len(pair[1]))
                children = [{"region_id": f"local-computation:{key}:{fragment[0]}", "blocks": [key],
                             "source_lines": sorted(set(fragment))}]
        # A wrapper cycle with the very same commits, children and continuation is the same experiment.
        fingerprint = (work, children, loop["exits"])
        if not review and any(inner < body and fingerprint == previous for inner, previous, _ in candidates):
            continue
        region_id = "complete-loop:" + (loop.get("header") or loop["id"])
        candidates.append((body, fingerprint, {
            "function_id": scope["id"], "region_id": region_id, "scope": "complete_loop",
            "blocks": loop["blocks"], "source_lines": sorted(lines), "children": children,
            "entries": loop["entries"], "exits": loop["exits"], "back_edges": loop["back_edges"],
            "gaps": loop["gaps"], "effects": work,
            **({"host_contract": {key: review[key] for key in ("caller", "continuation", "evidence")}} if review else {}),
            "evidence": "Reachable cycle with repeated state changes. Confirm the observable commit, "
                        "bounds and continuation at every exit against the caller.",
        }))
    result = [row for _, _, row in candidates]
    parents = {row["region_id"] for row in result}
    local_scopes = {}
    for parent in result:
        for child in parent["children"]:
            key = child["region_id"]
            position = (frozenset(child["blocks"]), frozenset(child["source_lines"]))
            if key in parents or local_scopes.setdefault(key, position) != position:
                raise WorkspaceError(f"Candidate ID refers to multiple scopes in {scope['id']}: {key}")
    return result
