#!/usr/bin/env python3
"""Match typed Plan 9 CPG regions, compose adjacent loops and render their SVE body."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from plan9_count_flow import recognize as count_flow
from plan9_emit import signature_shape
from plan9_flow import ValueFlow, guarded_regions
from plan9_mixed_flow import mixed_encoders
from plan9_operators_fusion import proposals, render_fusion
from plan9_operators_patterns import PATTERNS, address_space, anchors, memory_accesses
from plan9_operators_recognize import (
    STACK,
    bit_index_full,
    contiguous_map_full,
    counted_map,
    f64_full,
    integer_full,
    integer_loop,
)
from plan9_operators_scan import byte_scan_full
import plan9_library
import plan9_recognition as recognition
from plan9_packing_flow import FAMILIES as PACKING_FAMILIES
from plan9_packing_flow import recognize as packing_flow
from plan9_prefix_flow import recognize as prefix_flow
from plan9_prefix_region import recognize_regions as prefix_windows
from plan9_vector_lookup_flow import recognize as vector_lookup

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "plan9-arm64"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def catalog(*, include_tests=True):
    registry = read(ASSETS / "operators/registry.json")
    suites = {s["family"] for s in read(ASSETS / "optimizations/tests/cases.json")["suites"]} if include_tests else set()
    families, structures, atomic = {}, [], []

    def add(family, required, binding, test_family):
        rule = families.setdefault(
            family, {"id": family, "required": required, "templates": [], "test_suites": []}
        )
        if rule["required"] != required:
            raise ValueError("Implementation changes the recognition contract: " + family)
        rule["templates"].append(binding)
        if test_family in suites and test_family not in rule["test_suites"]:
            rule["test_suites"].append(test_family)

    for block in read(ASSETS / "optimizations/regions.json")["templates"]:
        if block["kind"] == "atom-expansion":
            atomic.append(block["id"])
            continue
        metadata = block.get("region_match")
        if not metadata:
            raise ValueError("Block lacks region_match: " + block["id"])
        family, required, isa = metadata["family"], metadata["required"], metadata["isa"]
        test = metadata.get("test_family", family)
        add(
            family,
            required,
            {
                "id": block["id"],
                "scope": "region",
                "isa": isa,
                "conditions": block["conditions"],
                "features": block["features"],
                "corpus_ids": block["corpus_ids"],
            },
            test,
        )
    for item in read(ASSETS / "optimizations/kernels.json")["templates"]:
        if item["kind"] == "structure":
            structures.append(item["id"])
            continue
        name = item["semantic"]
        family = registry["function_families"].get(name, name)
        required = (
            families[family]["required"] if family in families else registry["function_contracts"][name]
        )
        add(
            family,
            required,
            {
                "id": item["id"],
                "scope": "function",
                "isa": item["variant"],
                "signature": item["signature"],
                "conditions": item["constraints"],
                "features": item["features"],
                "corpus_ids": item.get("corpus_ids", []),
            },
            family,
        )
    return {
        "schema_version": 1,
        "families": {k: {**v, "source_patterns": PATTERNS.get(k, ())} for k, v in families.items()},
        "structures": structures,
        "atomic_blocks": atomic,
        "test_suites": sorted(suites),
    }


def match_id(fn, family, blocks, scope):
    return f"{fn['id']}/{scope}/{'-'.join(blocks)}/{family}"


def closed_region(fn, region):
    reached = set(fn["reachable_blocks"])
    return set(region["blocks"]) <= reached and not any(
        e.get("unresolved_reason") or e["kind"] in {"call", "trap", "unresolved"}
        for e in fn["edges"]
        if e["from"] in region["blocks"]
    )


def claim_nodes(claim, allowed):
    if not isinstance(claim, dict) or not isinstance(claim.get("reason"), str) or not claim["reason"].strip():
        raise ValueError("Each proof claim needs the static reasoning that connects its nodes to its value")
    nodes = claim.get("nodes")
    if not isinstance(nodes, list) or not nodes or any(n not in allowed for n in nodes):
        raise ValueError("Proof cites unknown or unrelated CPG nodes")
    return nodes


def host_evidence(cpg):
    # A host-bound contract may cite declarations, real callsites and guards in
    # their enclosing functions. A text label or stale line number cannot satisfy it.
    edges = defaultdict(list)
    reverse = defaultdict(list)
    for edge in cpg["edges"]:
        edges[edge["from"]].append(edge)
        reverse[edge["to"]].append(edge)
    linked = defaultdict(set)
    for fn in cpg["functions"]:
        targets = {fn["id"]}
        stack = list(targets)
        while stack:
            for e in reverse[stack.pop()]:
                if (
                    e["kind"]
                    in {"go_declaration", "go_direct_call", "go_call", "direct_call", "calls", "contains"}
                    and e["from"] not in targets
                ):
                    targets.add(e["from"])
                    stack.append(e["from"])
        nodes = set(targets)
        for key in targets:
            for e in edges[key]:
                if e["kind"] == "contains":
                    nodes.add(e["to"])
                    nodes.update(t["from"] for t in reverse[e["to"]] if t["kind"] == "control_dependency")
        linked[fn["id"]] = nodes
    return linked


EXCHANGES = {"XCHGB", "XCHGW", "XCHGL", "XCHGQ"}

# Structured five-dimension proof for vectorized bitstream writers (z02):
# the built-in flow analysis only recognizes the scalar mixed_encoders write
# shape; these dimensions give vectorized writers (K-mask scatter windows,
# VMOVDQU+VEXTRACTI128 lanes) an explicit proof channel instead of a silent
# drop. The proof is verification-backed (differential harness), not formally
# derived - see workflow "AVX 编码写出等价性".
_WRITER_FACT_DIMENSIONS = (
    "write_order",
    "scatter_overlap",
    "capacity_exit",
    "consumed",
    "residual_bits",
)


def validate_vectorized_writer(claim, match, known, allowed_nodes):
    """Validate the structured five-dimension facts map closing a
    graph-ordered-bitstream-writer obligation for a vectorized writer."""
    if claim.get("mode") != "vectorized-writer":
        raise ValueError("vectorized-writer proof mode must be vectorized-writer")
    facts = claim.get("facts")
    if not isinstance(facts, dict) or not facts:
        raise ValueError("vectorized-writer proof needs a non-empty facts map")
    missing = [d for d in _WRITER_FACT_DIMENSIONS if d not in facts]
    if missing:
        raise ValueError("vectorized-writer proof missing dimensions: " + ", ".join(missing))
    unknown_dims = [d for d in facts if d not in _WRITER_FACT_DIMENSIONS]
    if unknown_dims:
        raise ValueError("vectorized-writer proof has unknown dimensions: " + ", ".join(unknown_dims))
    scope_nodes = set(match["instructions"]) | set(match.get("coverage", {}).get("host_instructions", []))
    for dim, row in facts.items():
        if not isinstance(row, dict):
            raise ValueError("vectorized-writer fact %s must be an object" % dim)
        nodes = row.get("nodes") or []
        claim_text = row.get("claim")
        if not nodes or not isinstance(claim_text, str) or not claim_text.strip():
            raise ValueError("vectorized-writer fact %s needs nodes and a claim" % dim)
        unknown = [n for n in nodes if n not in known]
        if unknown:
            raise ValueError(
                "vectorized-writer fact %s cites unknown nodes: %s" % (dim, ", ".join(unknown)))
        outside = [n for n in nodes if n not in scope_nodes and n not in allowed_nodes]
        if outside:
            raise ValueError(
                "vectorized-writer fact %s cites out-of-scope instructions: %s" % (dim, ", ".join(outside)))
    closed = {}
    for dim, row in facts.items():
        closed["vectorized-writer:" + dim] = {
            "nodes": row.get("nodes") or [],
            "claim": row.get("claim") or "",
        }
    return closed


def contradiction(code, rule, arch="amd64"):
    for i in code:
        op = i["op"]
        if (
            op in EXCHANGES
            and (i.get("memory") or any(a.get("kind") == "memory" for a in i.get("operands", [])))
            or op.startswith(("LOCK", "CMPXCHG", "LDAXR", "STLXR"))
        ):
            return "atomic or synchronization effect in the replacement footprint", i["id"]
        if rule["required"].get("effects") == "read-only" and any(
            m.get("access") in ("write", "read-write") and address_space(a, arch) == "data"
            for m, a in memory_accesses(i)
        ):
            return "observable memory write in a read-only operator", i["id"]
    return None


def checked_static(fn, region, rule):
    """Do not allow contradictory source effects to pass via reviewed facts."""
    if not closed_region(fn, region) or region.get("gaps"):
        return False
    code = [i for b in fn["blocks"] if b["id"] in region["blocks"] for i in b["instructions"]]
    for i in code:
        if i["op"] in EXCHANGES and not (
            len(i.get("operands", [])) == 2 and all(a.get("kind") == "register" for a in i["operands"])
        ):
            return False
        if rule["required"].get("effects") == "read-only" and any(
            m.get("access") not in ("read", "write", "read-write")
            or (m["access"] != "read" and address_space(a, fn["goarch"]) != "abi-slot")
            for m, a in memory_accesses(i)
        ):
            return False
    return contradiction(code, rule, fn["goarch"]) is None


RESULT_FAMILIES = {"byte-count-equal", "bounded-first-difference"}
MIXED_FAMILIES = {"table-code-encode", "packed-token-encode"}
GRAPH_ONLY_FAMILIES = RESULT_FAMILIES | PACKING_FAMILIES | MIXED_FAMILIES


def source_result_layout(family, declarations, out_pointer):
    """The same FP offset can be an input in another declaration."""
    expected = ("[]uint8", "uint8" if family == "byte-count-equal" else "[]uint8")
    words = {"int", "uint", "int64", "uint64", "uintptr"}
    if not declarations:
        return "unproved"
    status = "proved"
    for declaration in declarations:
        shape = signature_shape(declaration["signature"])
        if shape is None:
            status = "unproved"
            continue
        params, results = shape
        if out_pointer:
            if len(params) != 3 or results:
                return "incompatible"
            args, result = params[:2], params[-1].removeprefix("*")
            if not params[-1].startswith("*"):
                return "incompatible"
        else:
            if len(params) != 2 or len(results) != 1:
                return "incompatible"
            args, result = params, results[0]
        if args != expected or result not in words:
            # An alias may match; concrete built-in types with the wrong layout cannot.
            builtin = words | {
                "bool",
                "string",
                "int8",
                "uint8",
                "int16",
                "uint16",
                "int32",
                "uint32",
                "float32",
                "float64",
                "complex64",
                "complex128",
            }
            if any(got != want and got.lstrip("[]*") in builtin for got, want in zip(args, expected)):
                return "incompatible"
            if result not in words and result in builtin:
                return "incompatible"
            status = "unproved"
    return status


def automatic(fn, reached, flow, engine=None, skip_families=()):
    """Yield proposals from the operator-library engine first, then the legacy
    recognizers. Families in skip_families keep their library recognition only
    (library mode); without it the recognizers stay the fallback as before."""
    if fn["goarch"] != "amd64":
        return
    if engine is not None:
        yield from engine(fn, reached, flow)
    yield from packing_flow(fn, reached, flow)
    yield from vector_lookup(fn, reached, flow)
    yield from mixed_encoders(fn, reached, flow)
    yield from prefix_windows(fn, reached, flow)
    result_proved = False
    for recognize in (count_flow, prefix_flow):
        result = recognize(fn, reached, flow)
        if result:
            if result["family"] in skip_families:
                continue
            result_proved = True
            yield result
    if not result_proved:
        for sub_fn, arm, guard in guarded_regions(fn, reached, flow):
            for recognize in (count_flow, prefix_flow):
                result = recognize(sub_fn, arm, flow)
                if result and result["family"] not in skip_families:
                    yield {**result, "entry_guard": guard}
    # Separate recognizers verify the complete setup, body, exit, and tail
    # semantics before widening their conclusion to a whole function.
    for recognize in (
        f64_full,
        bit_index_full,
        integer_full,
        contiguous_map_full,
        byte_scan_full,
    ):
        result = recognize(fn, reached)
        if result and result["family"] not in skip_families:
            yield result
    by_id = {b["id"]: b for b in reached}
    for region in fn["regions"]:
        if region["kind"] != "loop" or len(region["blocks"]) != 1 or not closed_region(fn, region):
            continue
        reduction = integer_loop(fn, region)
        if reduction and reduction["family"] not in skip_families:
            yield reduction
        shape = counted_map(by_id[region["header"]])
        if shape and shape["family"] not in skip_families:
            requirements = [
                "iteration-count-and-start",
                "contiguous-readable-writable-spans",
                "resume-live-state",
            ]
            if shape["constant_regs"]:
                requirements.append("invariant-scalar-broadcast")
            if shape["family"] in {"f64-add-constant", "f64-multiply-constant", "vector-add-f32"}:
                requirements.append("normal-fp-environment")
            if len(set(shape["src"] + [shape["dst"]])) > 1:
                requirements.append("exact-or-disjoint-or-guard")
            yield {
                "scope": "loop",
                "blocks": region["blocks"],
                "family": shape["family"],
                "map": shape,
                "facts": {"element_bits": shape["size"] * 8, "step": shape["step"]},
                "requirements": requirements,
            }


def compute_body(fn, full, rule):
    """Split a proved computation from the Go ABI reads, result slots and returns.

    Only the complete recognizers can establish that this region includes the
    source epilogue's scalar computations. A catalog entry alone cannot do so.
    """
    if not any(t["scope"] == "region" for t in rule["templates"]):
        return
    ids, block_ids, inputs, exits = [], [], [], []
    result_flow = full.get("result_flow", {})
    out_stores = (
        set(result_flow.get("writes", [])) if result_flow.get("destination") == "out-pointer" else set()
    )
    pointer_setup = set(result_flow.get("pointer_loads", []))
    for b in fn["blocks"]:
        if b["id"] not in full["blocks"]:
            continue
        for i in b["instructions"]:
            args = ["".join(a.split()) for a in i["args"]]
            if i["op"] in {"RET", "RETQ"}:
                exits.append({"instruction": i["id"], "role": "return"})
            elif i["id"] in out_stores:
                exits.append(
                    {
                        "instruction": i["id"],
                        "role": "write-through-result-pointer",
                        "source": args[0],
                        "address": i["operands"][1],
                    }
                )
            elif i["op"].startswith("MOV") and len(args) == 2 and STACK.fullmatch(args[1]):
                exits.append(
                    {"instruction": i["id"], "role": "write-result", "source": args[0], "slot": args[1]}
                )
            elif i["op"].startswith("MOV") and len(args) == 2 and STACK.fullmatch(args[0]):
                inputs.append({"instruction": i["id"], "slot": args[0], "register": args[1]})
            elif i["id"] in pointer_setup:
                inputs.append(
                    {
                        "instruction": i["id"],
                        "role": "result-pointer-copy",
                        "source": args[0],
                        "register": args[1],
                    }
                )
            else:
                # A register-only block cannot consume a memory operand in situ.
                if any(STACK.fullmatch(a) for a in args):
                    return
                ids.append(i["id"])
                if b["id"] not in block_ids:
                    block_ids.append(b["id"])
    if not ids or not exits:
        return
    facts = full["facts"]
    bound = facts.get("n") or facts.get("count") or facts.get("bounds_source")
    if not bound and full["family"] not in {"u64-lowest-set-index", "u64-highest-set-index"}:
        return
    # Scope and consumption describe the *source* contract. A final hardware
    # index rounded up to VL can never stand in for an observable source cursor.
    scope = "loop" if bound else "chunk"
    kind = "loop-with-tail" if bound else "register-computation"
    progress = (
        {"limit": bound, "on_exhaustion": "bound", "tail": "included"}
        if bound
        else {"elements": 1, "tail": "none"}
    )
    family = full["family"]
    if family == "bounded-first-difference":
        progress["on_first_difference"] = "return its exact zero-based byte offset"
    elif family == "byte-count-equal":
        progress["result_on_exhaustion"] = "count of all bytes equal to the needle"
    elif family in {"byte-find-any2", "bytes-index-byte"}:
        progress["on_match"] = "return first matching offset"
        progress["on_exhaustion"] = "return -1"
    elif family in {"ascii-valid", "ascii-printable"}:
        progress["on_invalid"] = "return false"
        progress["on_exhaustion"] = "return true"
    guard = full.get("entry_guard")
    guard_nodes = [guard["branch"]] if guard else []
    return {
        **full,
        "scope": scope,
        "blocks": block_ids,
        "instructions": ids,
        "evidence": guard_nodes
        + [i["id"] for b in fn["blocks"] if b["id"] in full["blocks"] for i in b["instructions"]],
        "coverage": {
            "kind": kind,
            "consumption": progress,
            "abi_inputs": inputs,
            "host_exits": exits,
            "resume": [e["instruction"] for e in exits],
            "host_instructions": guard_nodes + [r["instruction"] for r in inputs + exits],
            **({"entry_guard": guard} if guard else {}),
        },
        "subregion_id": kind,
    }


def intrinsic_scope(fn, proposal):
    scope = proposal["scope"]
    if scope == "function":
        return {
            "kind": "function",
            "consumption": {"contract": "complete ABI entry including all reachable exits"},
        }
    region = next(
        (
            r
            for r in fn["regions"]
            if r["blocks"] == proposal["blocks"] and r["kind"] == ("loop" if scope == "loop" else "block")
        ),
        None,
    )
    if region is None:
        return {"kind": "region", "consumption": {"contract": "as proved for this instruction footprint"}}
    return {
        "kind": "main-loop" if scope == "loop" else "chunk",
        "consumption": {
            "contract": "original iteration count and induction step"
            if scope == "loop"
            else "original accesses of this block",
            "step_elements": proposal.get("map", {}).get(
                "step", 1 if scope == "loop" and proposal.get("facts", {}).get("index") else None
            ),
            "source_cursor": proposal.get("map", {}).get("index") or proposal.get("facts", {}).get("index"),
            "source_count": proposal.get("map", {}).get("counter") or proposal.get("facts", {}).get("count"),
            "tail": "host retains reachable code outside this region",
        },
        "entries": region.get("entries", []),
        "exits": region.get("exits", []),
        "live_out": region.get("live_out", []),
    }


def build_match(fn, proposal, library):
    family = proposal["family"]
    scope = proposal["scope"]
    blocks = proposal["blocks"]
    ids = proposal.get("instructions") or [
        i["id"] for b in fn["blocks"] if b["id"] in blocks for i in b["instructions"]
    ]
    executable_scope = "function" if scope == "function" else "region"
    templates = [t for t in library[family]["templates"] if t["scope"] == executable_scope]
    # A function-only implementation can be extracted as a separately bound
    # helper only after proving its wrapper and register contract. Do not list
    # it as a composable block.
    wanted = list(proposal.get("requirements", []))
    if not templates:
        wanted.append("no-" + executable_scope + "-implementation")
    return {
        **proposal,
        "id": match_id(fn, family, blocks, scope)
        + ("/" + proposal["subregion_id"] if "subregion_id" in proposal else ""),
        "coverage": proposal.get("coverage") or intrinsic_scope(fn, proposal),
        "kind": "operator",
        "function_id": fn["id"],
        "instructions": ids,
        "evidence": proposal.get("evidence", ids),
        "templates": templates,
        "status": "pending" if wanted else "matched",
        "requirements": wanted,
    }


def _claim(selected, match):
    """Claim a match id, preserving the parameter flow when a legacy equivalent
    overwrites an engine match: derives/bindings describe the same region and
    the successor simply omits them."""
    previous = selected.get(match["id"])
    if previous is not None:
        for key in ("derives", "bindings"):
            if key not in match and key in previous:
                match[key] = previous[key]
    selected[match["id"]] = match


def match(cpg, proofs=None, *, flow=None, engine_mode="default"):
    """Match operator regions.

    engine_mode: "default" runs the operator-library engine before the legacy
    recognizers; "library" additionally silences the legacy recognizers and
    anchor recall for migrated families; "legacy" keeps the historical path.
    Admission rules are identical in every mode.
    """
    if cpg.get("schema_version") != 1 or not isinstance(cpg.get("nodes"), list):
        raise ValueError("Expected a version 1 CPG")
    plan9_library.validate_cpg_shape(cpg)
    library = catalog(include_tests=False)["families"]
    contracts = {
        fid: entry.get("contract", {})
        for fid, entry in plan9_library.load_operator_library().items()
    }
    anchor_families = library.keys() - (PACKING_FAMILIES | MIXED_FAMILIES)
    migrated = frozenset() if engine_mode == "legacy" else recognition.migrated_families()
    engine = recognition.make_engine() if migrated and engine_mode != "legacy" else None
    skip_families = migrated if engine_mode == "library" else frozenset()
    reviews = defaultdict(list)
    if proofs:
        if (
            proofs.get("schema_version") != 1
            or proofs.get("source_sha256") != cpg["source_sha256"]
            or proofs.get("go_source_sha256", {}) != cpg.get("go_source_sha256", {})
        ):
            raise ValueError("Reviewed proofs must name the exact assembly and Go source digests")
        for r in proofs.get("regions", []):
            reviews[r["function_id"]].append(r)
    obligations = dict((proofs or {}).get("obligations", {}))
    known = {n["id"] for n in cpg["nodes"]}
    hosts = host_evidence(cpg)
    flow = flow if flow is not None else ValueFlow(cpg)
    result = []
    gaps = []

    def resolve(m, fn):
        verified = obligations.pop(m["id"], {})
        if set(verified) - set(m["requirements"]):
            raise ValueError("Unknown proof obligation for " + m["id"])
        for k, claim in verified.items():
            if k in {"graph-observable-result"}:
                raise ValueError("A source result-flow proof is required for " + m["id"])
            if k == "graph-ordered-bitstream-writer":
                if claim.get("mode") != "vectorized-writer":
                    raise ValueError("A source result-flow proof is required for " + m["id"])
                scope_nodes = set(m["instructions"]) | set(m.get("coverage", {}).get("host_instructions", []))
                validate_vectorized_writer(claim, m, known, hosts[fn["id"]] | scope_nodes)
                writer_refs = sorted(
                    {n for row in claim.get("facts", {}).values() for n in row.get("nodes", [])})
                m["evidence"] = list(dict.fromkeys([*m["evidence"], *writer_refs]))
                continue
            if k in {"no-region-implementation", "no-function-implementation"}:
                raise ValueError("Missing an implementation resource")
            if k.startswith("fact."):
                key = k[5:]
                required = (library.get(m["family"]) or {}).get("required", {}).get(key)
                if required is None:
                    # The recognition engine emits fact.* obligations from the
                    # operator JSON contract; catalog region_match.required is
                    # the implementation-side subset. Validate against the
                    # declared contract when the catalog view lacks the key.
                    required = (contracts.get(m["family"]) or {}).get(key)
                    if required is None:
                        raise ValueError("Unknown fact obligation for " + m["id"] + ": " + k)
                if type(claim.get("value")) is not type(required) or claim["value"] != required:
                    raise ValueError("Source fact contradicts operator: " + k)
            refs = claim_nodes(claim, known)
            scope_nodes = set(m["instructions"]) | set(m.get("coverage", {}).get("host_instructions", []))
            if not set(refs) <= (hosts[fn["id"]] | scope_nodes):
                raise ValueError("Proof does not reference this operator or a linked host")
            m["evidence"] = list(dict.fromkeys([*m["evidence"], *refs]))
        m["proofs"] = verified
        m["requirements"] = [r for r in m["requirements"] if r not in verified]
        m["status"] = "pending" if m["requirements"] else "matched"
        return m

    for fn in cpg["functions"]:
        reached = [b for b in fn["blocks"] if b.get("reachable")]
        if not reached:
            continue
        declarations = [h for h in cpg.get("go_hosts", []) if fn["id"] in h.get("assembly", [])]
        selected = {}
        incompatible = set()
        for p in automatic(fn, reached, flow, engine=engine, skip_families=skip_families):
            out_pointer = p.get("result_flow", {}).get("destination") == "out-pointer"
            if p.get("result_flow"):
                layout = source_result_layout(p["family"], declarations, out_pointer)
                if layout == "incompatible":
                    incompatible.add(p["family"])
                    gaps.append(
                        {
                            "function_id": fn["id"],
                            "scope": "function",
                            "family": p["family"],
                            "status": "not_applicable",
                            "reason": "Go input/result layout conflicts with the ABI slots",
                            "evidence": [h["id"] for h in declarations],
                        }
                    )
                    continue
                if layout == "unproved":
                    p["requirements"].append("host-result-slot-and-input-layout")
                p["result_flow"]["declarations"] = [h["id"] for h in declarations]
            if not out_pointer and "entry_guard" not in p:
                m = build_match(fn, p, library)
                _claim(selected, m)
            if p["scope"] == "function":
                body = compute_body(fn, p, library[p["family"]])
                if body:
                    local = build_match(fn, body, library)
                    _claim(selected, local)
        all_code = {i["id"]: i for b in reached for i in b["instructions"]}
        for r in reviews.pop(fn["id"], []):
            reg = next((q for q in fn["regions"] if q["id"] == r["region_id"]), None)
            if not reg:
                raise ValueError("Reviewed region is absent from this graph")
            allowed = set(reg["instructions"]) | hosts[fn["id"]]
            facts = r["facts"]
            if not isinstance(facts, dict):
                raise TypeError("Reviewed facts must be a mapping")
            for value in facts.values():
                claim_nodes(value, allowed)
            values = {k: v["value"] for k, v in facts.items()}
            matched = False
            for family, rule in library.items():
                if not all(
                    type(values.get(k)) is type(v) and values[k] == v for k, v in rule["required"].items()
                ):
                    continue
                scope = {"function": "function", "loop": "loop", "block": "chunk"}[reg["kind"]]
                proposed_id = match_id(fn, family, reg["blocks"], scope)
                # Human evidence can complete a graph match. A citation alone
                # cannot turn an unrelated sequence into a computation.
                has_shape = proposed_id in selected or any(
                    anchors([all_code[n] for n in reg["instructions"]], flow, (family,), fn["goarch"])
                )
                if family in GRAPH_ONLY_FAMILIES and proposed_id not in selected:
                    has_shape = False  # ABI or range citations cannot prove the producer of a result.
                if not has_shape or not checked_static(fn, reg, rule):
                    conflict = contradiction([all_code[n] for n in reg["instructions"]], rule, fn["goarch"])
                    gaps.append(
                        {
                            "function_id": fn["id"],
                            "region_id": reg["id"],
                            "family": family,
                            "status": "not_applicable" if conflict else "pending",
                            "reason": conflict[0]
                            if conflict
                            else "missing operator data-flow anchor or unresolved effects/edges",
                            "evidence": [conflict[1]] if conflict else [],
                        }
                    )
                    continue
                matched = True
                scope = {"function": "function", "loop": "loop", "block": "chunk"}[reg["kind"]]
                p = {
                    "family": family,
                    "scope": scope,
                    "blocks": reg["blocks"],
                    "facts": values,
                    "evidence": list(dict.fromkeys(n for v in facts.values() for n in v["nodes"])),
                    "requirements": ["host-binding-and-exits"],
                }
                m = build_match(fn, p, library)
                if m["id"] not in selected:
                    _claim(selected, m)
            if not matched:
                gaps.append(
                    {
                        "function_id": fn["id"],
                        "region_id": reg["id"],
                        "status": "pending",
                        "reason": "no proved library contract",
                    }
                )
        for reg in fn["regions"]:
            scope = {"function": "function", "loop": "loop", "block": "chunk"}[reg["kind"]]
            code = [all_code[n] for n in reg["instructions"]]
            if reg["kind"] == "function" and reg["gaps"]:
                for family, found in anchors(code, flow, sorted(RESULT_FAMILIES), fn["goarch"]):
                    gaps.append(
                        {
                            "function_id": fn["id"],
                            "region_id": reg["id"],
                            "family": family,
                            "scope": scope,
                            "status": "pending",
                            "evidence": found,
                            "reason": "result flow unresolved in this function",
                            "source_gaps": reg["gaps"],
                        }
                    )
            if not closed_region(fn, reg) or reg["gaps"]:
                continue
            for family, found in anchors(code, flow, sorted(anchor_families), fn["goarch"]):
                if engine_mode == "library" and family in migrated:
                    continue  # library mode: migrated families are engine-only
                if family in incompatible and scope == "function":
                    continue
                if match_id(fn, family, reg["blocks"], scope) in selected:
                    continue
                if not checked_static(fn, reg, library[family]):
                    continue
                proposal = build_match(
                    fn,
                    {
                        "family": family,
                        "scope": scope,
                        "blocks": reg["blocks"],
                        "facts": {},
                        "evidence": found,
                        "requirements": [
                            *(["graph-observable-result"] if family in RESULT_FAMILIES else []),
                            *("fact." + key for key in library[family]["required"]),
                            "host-binding-and-exits",
                        ],
                    },
                    library,
                )
                _claim(selected, proposal)
        for m in selected.values():
            resolve(m, fn)
        fused = []
        for m in proposals(fn, selected.values(), declarations):
            m["function_id"] = fn["id"]
            m["id"] = match_id(fn, m["family"], m["blocks"], m["scope"])
            m["coverage"] = {
                "kind": "adjacent-loops",
                "consumption": {"done": "both complete source iteration domains", "fallback": "zero"},
                "continuations": m["fusion"]["continuations"],
                "exits": [
                    e for e in fn["edges"] if e["from"] in m["blocks"] and e.get("to") not in m["blocks"]
                ],
            }
            fused.append(resolve(m, fn))
        if not selected:
            conflict = contradiction(all_code.values(), {"required": {}}, fn["goarch"])
            gaps.append(
                {
                    "function_id": fn["id"],
                    "scope": "function",
                    "status": "not_applicable" if conflict else "pending",
                    "reason": conflict[0]
                    if conflict
                    else "no operator proof; retain individual atom candidates",
                    "evidence": [conflict[1]] if conflict else [],
                }
            )
        result.extend(selected.values())
        result.extend(fused)
    if reviews or obligations:
        raise ValueError("Proof for unknown function, region or match")
    return {
        "schema_version": 1,
        "source_sha256": cpg["source_sha256"],
        "matches": result,
        "gaps": gaps,
        "inventory": sorted(library),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="cmd", required=True)
    sub.add_parser("catalog")
    p = sub.add_parser("match")
    p.add_argument("--cpg", required=True)
    p.add_argument("--proofs")
    p = sub.add_parser("fuse")
    p.add_argument("--matches", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--bindings", required=True)
    args = cli.parse_args()
    try:
        if args.cmd == "catalog":
            value = catalog()
        elif args.cmd == "match":
            from plan9_pipeline import match as match_source

            value = match_source(Path(args.cpg), Path(args.proofs) if args.proofs else None)
        else:
            candidate = next((m for m in read(args.matches)["matches"] if m["id"] == args.id), None)
            if not candidate:
                raise ValueError("Unknown fusion candidate")
            print(render_fusion(candidate, read(args.bindings)), end="")
            return
        print(json.dumps(value, ensure_ascii=False, indent=2))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        cli.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
