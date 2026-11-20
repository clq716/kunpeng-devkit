"""Carry physical vector-indexed memory reads into the Stage 2 opportunity inventory."""

from collections import defaultdict
import re

from plan9_block_facts import GPR, NUMBER
from plan9_region_discovery import MASK_REGISTER, VECTOR_REGISTER, lookup_proposals, opcode, operands


# A prefetch, scatter, or register shuffle is not a read into destination lanes.
GATHER = re.compile(r"V(?:PGATHER(?:DD|DQ|QD|QQ)|GATHER(?:DPS|DPD|QPS|QPD))")
SCATTER = re.compile(r"V(?:PSCATTER(?:DD|DQ|QD|QQ)|SCATTER(?:DPS|DPD|QPS|QPD))")
INDEXED_ADDRESS = re.compile(
    rf"(?:{NUMBER})?(?:\((?P<base>[^()]+)\))?\((?P<index>[XYZ]\d+)\*[1248]\)")


def vector_address(raw):
    dest = INDEXED_ADDRESS.fullmatch(raw)
    if not dest or not VECTOR_REGISTER.fullmatch(dest["index"]):
        return None
    return dest if not dest["base"] or GPR.fullmatch(dest["base"]) else None


def indexed_read(item):
    args = operands(item)
    if not GATHER.fullmatch(opcode(item)) or len(args) != 3 or not VECTOR_REGISTER.fullmatch(args[2]):
        return False
    return bool((VECTOR_REGISTER.fullmatch(args[0]) and vector_address(args[1]))  # VEX
                or (vector_address(args[0]) and MASK_REGISTER.fullmatch(args[1])))  # EVEX


def scatter_address(item):
    """Identify an observable masked destination without inferring lane order or non-aliasing."""
    args = operands(item)
    if (not SCATTER.fullmatch(opcode(item)) or len(args) != 3
            or not VECTOR_REGISTER.fullmatch(args[0]) or not MASK_REGISTER.fullmatch(args[1])):
        return None
    dest = vector_address(args[2])
    return args[2] if dest and dest["base"] != "SP" else None


def indexed_read_regions(scope, declared):
    """Keep reads with a vector index and destination, including loop setup and tails.

    These are opportunities, not assertions about safe table bounds, masks, or
    ordering. The template matcher and model still have to discharge that contract.
    """
    if scope["goarch"] != "amd64":
        return list(declared)
    covered = {line for row in declared for line in row["source_lines"]}
    reachable = set(scope["reachable_blocks"])
    blocks = {block["id"]: block for block in scope["blocks"]}
    missing = {}
    for key, block in blocks.items():
        if key in reachable:
            reads = [item for item in block["instructions"] if item["line"] not in covered and indexed_read(item)]
            if reads:
                missing[key] = reads
    if not missing:
        return list(declared)

    outgoing = defaultdict(list)
    for edge in scope["edges"]:
        if edge.get("to") in blocks and edge["kind"] != "call":
            outgoing[edge["from"]].append(edge)
    # Preserve the existing compound region when it includes this exact lookup.
    # Only unmatched physical reads get a new candidate identity.
    compound, compound_lines = {}, {}
    for proposal in lookup_proposals(scope, blocks, outgoing):
        anchor = proposal["regions"][0]["blocks"][0]
        identifier = proposal["pattern"] + ":" + anchor
        compound_lines[identifier] = {item["line"] for item in proposal["evidence"]}
        for item in proposal["evidence"]:
            if item["block"] == anchor and GATHER.fullmatch(item["op"]):
                compound[anchor, item["line"]] = identifier

    rows = {row["region_id"]: dict(row) for row in declared}
    for block, reads in missing.items():
        groups = defaultdict(list)
        for item in reads:
            key = compound.get((block, item["line"]), "vector-indexed-read:" + block)
            groups[key].append(item)
        for key, group in groups.items():
            ordered = [item["line"] for item in group]
            flow = "; ".join(f"{item['line']} {opcode(item)} {' '.join(operands(item))}" for item in group)
            prior = rows.get(key)
            checked = "Reachable vector-indexed memory reads into destination lanes. Review bounds, masks and result uses. " + flow
            lines = set(ordered) | compound_lines.get(key, set())
            rows[key] = {"function_id": scope["id"], "region_id": key, "source_lines": sorted(
                lines.union(prior["source_lines"] if prior else [])),
                "evidence": prior["evidence"] + " " + checked if prior else checked}
    return list(rows.values())
