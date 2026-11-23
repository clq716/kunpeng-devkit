#!/usr/bin/env python3
"""Inventory, match and emit ordinary Plan 9 candidates from the stage 4 graph."""

import argparse
import json
import re
import tempfile
from collections import defaultdict
from pathlib import Path

import plan9_atoms as atoms
import plan9_emit as emit
import plan9_library
import plan9_operators as operators
from plan9_bindings import check_host_label, expand_block, register_name
from plan9_compound_flow import FLAGS, CompoundFlow
from plan9_flow import ValueFlow
from plan9_packing_flow import check_bindings as check_packing_bindings
from plan9_prefix_region import adapt_prefix

ROOT = emit.DEFAULT_ASSETS
SLOT = re.compile(r"\s*// SLOT: ([A-Za-z_]\w*)\s*")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def catalog():
    functions = emit.load_index(ROOT / "optimizations")["templates"]
    regions = read(ROOT / "optimizations/regions.json")["templates"]
    suites = read(ROOT / "optimizations/tests/cases.json")["suites"]
    library = operators.catalog()
    families = library["families"]
    rule_for = {t["id"]: key for key, family in families.items() for t in family["templates"]}
    return {
        "schema_version": 1,
        "operators": library,
        "library": plan9_library.report(),
        "atoms": atoms.coverage(),
        "kernels": [
            {
                "id": f["id"],
                "kind": f["kind"],
                "semantic": f["semantic"],
                "variant": f["variant"],
                "files": f["files"],
                "rule": rule_for.get(f["id"]),
                "role": "host-structure" if f["kind"] == "structure" else "whole-function",
            }
            for f in functions
        ],
        "regions": [
            {
                "id": b["id"],
                "kind": b["kind"],
                "region_match": b.get("region_match"),
                "file": b["file"],
                "rule": rule_for.get(b["id"]),
                "role": "atom-expansion" if b["kind"] == "atom-expansion" else "region",
                "corpus_ids": b["corpus_ids"],
            }
            for b in regions
        ],
        "test_suites": [
            {
                "family": s["family"],
                "rules": [k for k, f in families.items() if s["family"] in f["test_suites"]],
                "cases": [c["id"] for c in s["cases"]],
            }
            for s in suites
        ],
    }



def pattern_carried(match):
    """Pattern-declared carried map {template param: shape variable}.

    Enforces the homestead contract at generation time: every declared
    carried variable must be bound to a register that the kernel template
    produces as an output, so the loop-carried value the source hands to the
    host is never silently dropped."""
    return match.get("carried") or {}


def site_forms(forms):
    # Each match records the fields needed for binding. Rule descriptions stay in the catalog.
    fields = (
        "rule_id",
        "corpus_ids",
        "op",
        "operands",
        "requires",
        "output_arguments",
        "implementation",
        "scope",
    )
    return [{key: form[key] for key in fields if key in form} for form in forms]


def pointer_write_sites(graph):
    return {
        ins["id"]: (fn["id"], ins["gc_pointer_writes"])
        for fn in graph["functions"]
        for block in fn["blocks"]
        if block.get("reachable")
        for ins in block["instructions"]
        if ins.get("gc_pointer_writes")
    }


def match(cpg_path, proofs_path, engine_mode="default"):
    graph = read(cpg_path)
    require(graph.get("schema_version") == 1, "Unsupported CPG schema")
    atom_rows = []
    pointer_writes = pointer_write_sites(graph)
    flow = ValueFlow(graph)

    def graph_evidence(nodes):
        return [
            {
                **{key: n.get(key, []) for key in ("reads", "writes", "memory", "undefined_flags", "gaps")},
                "instruction_id": n["id"],
                **({"lane_effect": n["lane_effect"]} if "lane_effect" in n else {}),
                "flag_consumers": {
                    v: sorted(uses) for v in n["writes"] if v in FLAGS and (uses := flow.uses(n["id"], v))
                },
            }
            for n in nodes
        ]

    for fn in graph["functions"]:
        if fn["goarch"] != "amd64":
            continue
        blocks = {b["id"]: b for b in fn["blocks"] if b.get("reachable")}
        incoming = {key: [] for key in blocks}
        for edge in fn["edges"]:
            if edge["from"] in blocks and edge.get("to") in blocks:
                incoming[edge["to"]].append(edge)
        compounds = CompoundFlow(fn, blocks, incoming, flow)
        for block in blocks.values():
            instructions = block["instructions"]
            for i, ins in enumerate(instructions):
                previous = (
                    [instructions[i - 1]]
                    if i
                    else [blocks[e["from"]]["instructions"][-1] for e in incoming[block["id"]]]
                )
                prefixed = any(x["op"] in ("LOCK", "REP", "REPN", "REPNE", "REPE") for x in previous)
                choices = (
                    []
                    if prefixed or ins["id"] in pointer_writes
                    else site_forms(
                        atoms.match_instruction(ins["op"], ins["args"], operands=ins.get("operands"))
                    )
                )
                ins["atomic_forms"] = [
                    {key: f[key] for key in ("rule_id", "corpus_ids", "op")} for f in choices
                ]
                if choices:
                    atom_rows.append(
                        {
                            "function_id": fn["id"],
                            "instruction_id": ins["id"],
                            "op": ins["op"],
                            "args": ins["args"],
                            "operands": ins["operands"],
                            "source_effects": graph_evidence([ins]),
                            "forms": choices,
                        }
                    )
                if prefixed:
                    continue
                for path, roles, forms, proof in compounds.matches(ins):
                    ids = [x["id"] for x in path]
                    if pointer_writes.keys() & set(ids):
                        continue
                    choices = site_forms(forms)
                    footprints = path[-1].setdefault("atomic_sequence_footprints", {})
                    for f in choices:
                        footprints.setdefault(f["rule_id"], []).append(ids)
                    path[-1].setdefault("atomic_sequences", []).extend(f["rule_id"] for f in choices)
                    atom_rows.append(
                        {
                            "function_id": fn["id"],
                            "instruction_ids": ids,
                            "instructions": [
                                {k: x[k] for k in ("id", "op", "args", "operands")} for x in path
                            ],
                            "role_instruction_ids": [x["id"] for x in roles],
                            "forms": choices,
                            "source_effects": graph_evidence(path),
                            "flow_proof": proof,
                        }
                    )
    matches = operators.match(graph, read(proofs_path) if proofs_path else None, flow=flow, engine_mode=engine_mode)
    for ident, (function_id, fields) in pointer_writes.items():
        matches["gaps"].append(
            {
                "function_id": function_id,
                "status": "pending",
                "reason": "Go pointer-field write requires a Go host update: "
                + ", ".join(sorted({field["param"] + "." + field["field"] for field in fields})),
                "requirements": ["host-go-pointer-writeback"],
                "evidence": [ident, *sorted({field["host_id"] for field in fields})],
                "gc_pointer_writes": fields,
            }
        )
    for candidate in matches["matches"]:
        if pointer_writes.keys() & set(candidate["instructions"]):
            candidate["requirements"].append("host-go-pointer-writeback")
            candidate["status"] = "pending"
    matches["cpg_sha256"] = emit.digest(cpg_path.read_bytes())
    matches["atoms"] = atom_rows
    normalized = {
        row["instruction_id"]: sorted({f["rule_id"] for f in row["forms"]})
        for row in atom_rows
        if "instruction_id" in row
    }
    by_start = {}
    for row in matches["atoms"]:
        if "instruction_ids" in row:
            by_start.setdefault(row["instruction_ids"][0], []).append(row)
    for m in matches["matches"]:
        footprint = set(m["instructions"])
        m["atomic_forms"] = {n: normalized[n] for n in m["instructions"] if n in normalized}
        sequences = [
            row
            for node in m["instructions"]
            for row in by_start.get(node, ())
            if footprint.issuperset(row["instruction_ids"])
        ]
        if sequences:
            m["recognized_sequences"] = [
                {
                    "instructions": row["instruction_ids"],
                    "forms": row["forms"],
                    "flow_proof": row["flow_proof"],
                }
                for row in sequences
            ]
    return matches


def evidence(data, keys):
    require(
        isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k].strip() for k in keys),
        "Missing evidence for " + ", ".join(keys),
    )


def vector_template(component, match, function, features):
    """Resolve an omitted template for a reviewed source vector computation."""
    template = component.get("template_id")
    source = component.get("source_vector")
    if source is None:
        return template
    require(match and match["status"] == "matched", "Source vector evidence requires a proved operator match")
    evidence(source, ("reason",))
    instructions = source.get("instructions")
    require(
        isinstance(instructions, list)
        and instructions
        and all(isinstance(value, str) and value for value in instructions),
        "Identify the source vector computation by CPG instruction IDs",
    )
    reachable = {
        ins["id"] for block in function["blocks"] if block.get("reachable") for ins in block["instructions"]
    }
    require(
        set(instructions) <= reachable.intersection(match["instructions"])
        and len(set(instructions)) == len(instructions),
        "Source vector evidence must identify distinct reachable instructions in the selected match",
    )
    if template is not None:
        return template
    sve = [
        item["id"]
        for item in match["templates"]
        if item["isa"] == "sve" and set(item.get("features", [])) <= features
    ]
    require(
        sve, "No SVE template for this match and target features; record the reason and select a fallback"
    )
    require(len(sve) == 1, "Select the SVE template whose constraints match the reviewed source region")
    return sve[0]


def write_bundle(output, files, manifest):
    manifest["outputs"] = {name: emit.digest(content) for name, content in files.items()}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        folder = Path(temp) / "candidate"
        folder.mkdir()
        for name, content in files.items():
            (folder / name).write_text(content, encoding="utf-8")
        (folder / "candidate.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        require(not output.exists(), "Candidate directory already exists; use a new revision path")
        folder.rename(output)
    return manifest


def generate(args):
    graph = read(args.cpg)
    source_root = args.source_root or graph.get("source_root")
    require(source_root, "Supply --source-root for a graph exported without its source location")
    for paths in (graph["source_sha256"], graph.get("go_source_sha256", {})):
        for name, expected in paths.items():
            path = Path(source_root) / name
            require(
                emit.digest(path.read_bytes()) == expected, f"Source changed since graph extraction: {path}"
            )
    review = match(args.cpg, args.proofs)
    recipe = read(args.recipe)
    require(recipe.get("schema_version") == 1, "Expected recipe schema_version 1")
    if "function_id" not in recipe:
        require(
            not (recipe.get("skeleton_files") and recipe.get("variants_spec")),
            "skeleton-style recipe (skeleton_files + variants_spec) has no function_id — "
            "it must go through plan9_recipe_gen.py compose, not the component-binding "
            "generate route (z2: bare KeyError 'function_id' on generate-flate-decode)",
        )
        require(False, "recipe has no function_id — the component-binding generate route needs one")
    fn = next((f for f in graph["functions"] if f["id"] == recipe["function_id"]), None)
    require(fn is not None, "Unknown source function")
    if "cpg_sha256" in recipe:
        require(recipe["cpg_sha256"] == review["cpg_sha256"], "CPG changed since binding")
    for key in ("package", "symbol"):
        require(
            emit.IDENTIFIER.fullmatch(recipe[key])
            and recipe[key] not in emit.GO_KEYWORDS
            and recipe[key] != "_",
            "Invalid Go name " + key,
        )
    for key in ("entry", "candidate_id", "reference", "baseline", "dispatch"):
        require(isinstance(recipe.get(key), str) and recipe[key].strip(), "Missing " + key)
    evidence(recipe.get("host_evidence"), ("signature", "bounds", "effects"))
    pointer_writes = {
        ident: fields
        for ident, (function_id, fields) in pointer_write_sites(graph).items()
        if function_id == fn["id"]
    }
    if pointer_writes:
        evidence(recipe.get("host_evidence"), ("gc_writeback",))
    funcs = {f["id"]: f for f in emit.load_index(ROOT / "optimizations", check_files=False)["templates"]}
    blocks = {b["id"]: b for b in read(ROOT / "optimizations/regions.json")["templates"]}
    choices = {m["id"]: m for m in review["matches"] if m["function_id"] == fn["id"]}
    atom_forms = {
        m["instruction_id"]: m
        for m in review["atoms"]
        if m["function_id"] == fn["id"] and "instruction_id" in m
    }
    sequences = {
        tuple(m["instruction_ids"]): m
        for m in review["atoms"]
        if m["function_id"] == fn["id"] and "instruction_ids" in m
    }
    used, parts, slots, protected = [], {}, {}, set()
    features = set(recipe.get("features", []))
    versions = ["1.16"]
    whole = None
    for component in recipe["components"]:
        mid = component.get("match_id")
        m = choices.get(mid)
        source = (
            m["instructions"] if m else component.get("instruction_ids", [component.get("instruction_id")])
        )
        require(
            not pointer_writes.keys() & set(source),
            "Assembly component covers a Go pointer write; return scalar progress and update the field in Go",
        )
        tid = vector_template(component, m, fn, features)
        if mid is not None:
            require(m and m["status"] == "matched", f"Unproved operator {mid}")
            implementations = {t["id"]: t for t in m["templates"]}
            require(tid in implementations, f"{tid} does not implement match {mid}")
            if m["kind"] == "operator":
                require(
                    (implementations[tid]["scope"] == "function") == (m["scope"] == "function"),
                    "Template and source replacement extents differ",
                )
            footprint = set(m["instructions"])
            require(footprint and not protected.intersection(footprint), "Overlapping operator application")
            protected.update(footprint)
            details = {
                "operator_id": m["family"],
                "match_id": mid,
                "kind": m["kind"],
                "instructions": sorted(footprint),
                "scope": m["scope"],
                "coverage": m.get("coverage", {}),
                "isa": implementations[tid]["isa"],
                "evidence": m["evidence"],
                "source_atoms": m.get("source_atoms", []),
                "atomic_forms": m["atomic_forms"],
                "recognized_sequences": m.get("recognized_sequences", []),
                "bindings": m.get("bindings", {}),
                "derives": m.get("derives", {}),
            }
            if component.get("source_vector") is not None:
                details["source_vector"] = component["source_vector"]
            if "result_flow" in m:
                details["result_flow"] = m["result_flow"]
        elif "instruction_ids" in component:
            ids = tuple(component["instruction_ids"])
            ins = sequences[ids]
            rid = component["rule_id"]
            require(
                not protected.intersection(ids) and any(x["rule_id"] == rid for x in ins["forms"]),
                f"Unmatched or overlapping source sequence {rid}",
            )
            require(
                ins["flow_proof"]["standalone"],
                f"Source sequence {rid} needs host preservation of interleaved instructions or live outputs",
            )
            protected.update(ids)
            by_id = {n["id"]: n for n in ins["instructions"]}
            body = atoms.emit_sequence(
                rid,
                [by_id[n] for n in ins["role_instruction_ids"]],
                component["bindings"],
                component["evidence"],
            )
            details = {
                "kind": "atom",
                "rule_id": rid,
                "instructions": ids,
                "flow_proof": ins["flow_proof"],
                "evidence": component["evidence"],
                "source_effects": ins["source_effects"],
            }
        elif "instruction_id" in component:
            ins = atom_forms[component["instruction_id"]]
            rid = component["rule_id"]
            require(
                ins["instruction_id"] not in protected and any(x["rule_id"] == rid for x in ins["forms"]),
                f"Unmatched or overlapping atom {rid}",
            )
            protected.add(ins["instruction_id"])
            body = atoms.emit_atom(
                rid,
                ins["op"],
                ins["args"],
                component["bindings"],
                component["evidence"],
                operands=ins["operands"],
            )
            details = {
                "kind": "atom",
                "rule_id": rid,
                "instructions": [ins["instruction_id"]],
                "forms": [x for x in ins["forms"] if x["rule_id"] == rid],
                "evidence": component["evidence"],
                "source_effects": ins["source_effects"],
                "source_operands": ins["operands"],
            }
        else:
            require(
                tid in funcs and funcs[tid]["kind"] == "structure",
                "A calculation needs an operator or atom match",
            )
            details = {"kind": "structure"}
        if tid is not None:
            details["template_id"] = tid
        if tid in funcs:
            item = funcs[tid]
            require(
                len(recipe["components"]) == 1 and (not m or m["scope"] == "function"),
                "Complete function template needs a whole-function contract",
            )
            evidence(component.get("conditions_checked"), item["constraints"])
            declarations = [
                h["signature"] for h in graph.get("go_hosts", []) if fn["id"] in h.get("assembly", [])
            ]
            if item["kind"] == "kernel" and (
                not declarations
                or any(
                    emit.signature_shape(sig) != emit.signature_shape(item["signature"])
                    for sig in declarations
                )
            ):
                evidence(recipe["host_evidence"], ["signature_adapter"])
            details["source_signatures"] = declarations
            details["target_signature"] = item["signature"]
            whole = emit.load_template(ROOT / "optimizations", item)
        elif tid in blocks:
            item = blocks[tid]
            # Parameter flow (dual-track): templates may declare consumes
            # {param: "derives.<key>"}; the recognition derives fill those
            # template parameters automatically, with recipe bindings keeping
            # priority. The legacy special-case paths below stay authoritative
            # and now cross-check against the declaration when both exist.
            consumes = item.get("consumes") or {}
            if consumes:
                require(m is not None, f"{tid} consumes derives but the component has no operator match")
                source_derives = m.get("derives") or {}
                for param, source in consumes.items():
                    require(
                        isinstance(source, str) and source.startswith("derives."),
                        f"consumes source for {param} must be derives.<key>",
                    )
                    require(param in item.get("parameters", {}), f"consumed {param} is not a template parameter")
                    key = source[len("derives."):]
                    require(key in source_derives, f"consumed derives key missing for {param}: {source}")
                    if param not in component.get("bindings", {}):
                        component["bindings"][param] = source_derives[key]
            if m and m["family"] in operators.MIXED_FAMILIES:
                # vector-encoder-producer proposals don't carry legacy layout
                # facts; the recipe bindings are authoritative in that case.
                layout = m["facts"].get("layout") or {}
                supplied = component["bindings"]
                require(
                    all(
                        k not in supplied or type(supplied[k]) is int and supplied[k] == v
                        for k, v in layout.items()
                    ),
                    "Layout binding contradicts the source graph",
                )
                component = {**component, "bindings": {**supplied, **layout}}
                details["source_layout"] = layout
            if m and m["family"] in operators.PACKING_FAMILIES:
                check_packing_bindings(m, component)
            body, details["binding"] = expand_block(ROOT / "optimizations/regions", item, component)
            if m and m["coverage"]["kind"] == "vector-byte-lookup":
                count = component["bindings"]["n"]
                require(
                    register_name(count) not in {register_name(r) for r in component["live_registers"]},
                    "Fixed lookup length overwrites a live host register",
                )
                body = f"MOVD ${m['facts']['elements']}, {count}\n" + body
                details["source_addresses"] = {k: m["facts"][k] for k in ("source", "table", "output")}
            if m and m["coverage"]["kind"] == "guarded-prefix-window":
                body = adapt_prefix(m, component, body)
                details["prefix_window"] = component["prefix_window"]
        elif m and m["kind"] == "fusion":
            require(tid == "fused-sve", "Unknown fusion implementation")
            item = {"features": ["sve"], "min_go": "1.16"}
            bindings = dict(component["bindings"])
            bindings["live_registers"] = sorted(
                set(bindings.get("live_registers", [])) | set(component.get("live_registers", []))
            )
            bindings["live_flags"] = bindings.get("live_flags", False) or component.get("live_flags", False)
            body = operators.render_fusion(m, bindings)
            details["fusion"] = m["fusion"]
        elif tid is None and details["kind"] == "atom":
            form = next(f for f in ins["forms"] if f["rule_id"] == rid)
            cpu_conditions = {
                "asimd_available": "asimd",
                "crc32_available": "crc32",
                "aes_available": "aes",
                "pmull_available": "pmull",
            }
            item = {
                "features": [value for key, value in cpu_conditions.items() if key in form["requires"]],
                "min_go": "1.16",
            }
            details["features"] = item["features"]
            body = "\n".join(body)
        else:
            raise ValueError(f"No renderer for {tid}")
        # Homestead lint: a declared carried variable must land on a template
        # output register - the loop-carried value the source hands to the host
        # is produced by the kernel, never silently dropped.
        carried = pattern_carried(m) if m else {}
        for tparam, var in carried.items():
            require(tparam in item.get("outputs", []),
                    f"carried {var} -> {tparam} is not a template output: the kernel must produce the loop-carried value")
            require(tparam in component.get("bindings", {}),
                    f"carried {tparam} has no binding: the loop-carried value has no register homestead")
        require(set(item["features"]) <= features, f"Missing target features for {tid}: {item['features']}")
        versions.append(item["min_go"])
        if whole is None:
            name = component["id"]
            require(emit.IDENTIFIER.fullmatch(name) and name not in slots, "Invalid or repeated host slot")
            slots[name] = (body.rstrip(), details)
        used.append(details)
    if whole is None:
        for role in ("go", "asm"):
            parts[role] = (args.recipe.parent / recipe[role + "_source"]).read_text(encoding="utf-8")

        lines = []
        for line in parts["asm"].splitlines():
            marker = SLOT.fullmatch(line)
            if not marker:
                lines.append(line)
                continue
            name = marker.group(1)
            require(name in slots, "Missing or repeated slot " + name)
            body, details = slots.pop(name)
            if "prefix_window" in details:
                check_host_label(parts["asm"], name, details["prefix_window"]["replay_label"])
            if details.get("operator_id") in operators.MIXED_FAMILIES:
                fallback = details["binding"]["bindings"]["fallback"]
                check_host_label(parts["asm"], name, fallback, separate_exit=True)
                details["width_fallback"] = fallback
            start = len(lines) + 1
            lines.extend(body.splitlines())
            details["assembly_lines"] = [start, len(lines)]
        parts["asm"] = "\n".join(lines) + "\n"
        require(not slots, f"Host does not insert slots {list(slots)}")
    else:
        parts = whole
        used[0]["assembly_lines"] = [1, len(whole["asm"].splitlines())]
    for role in parts:
        parts[role] = (
            parts[role].replace("{{PACKAGE}}", recipe["package"]).replace("{{FUNCTION}}", recipe["symbol"])
        )
        require(not emit.PLACEHOLDER.search(parts[role]), "Unexpanded placeholder in " + role)
    sve = any(u.get("isa") == "sve" for u in used)
    sve_forms = emit.sve_markers(parts["asm"])
    if sve:
        require(sve_forms, "SVE implementation has no instructions")
    if sve_forms:
        require("sve" in features, "Host dispatch must declare the sve feature for generated instructions")
    parts["asm"], encoding = emit.lower_assembly(
        parts["asm"], {"min_go": max(versions, key=emit.go_version)}, args
    )
    # WORD audit: every raw instruction word must sit in the SVE encoding
    # space (the same gate lower_assembly applies) or be a reviewed scalar
    # form. Hand-computed words cannot ride into a candidate unnoticed.
    from plan9_word_audit import audit_text
    audit_text(parts["asm"], "generated candidate")
    for component in used:
        start, end = component["assembly_lines"]
        rows = {line: value for line, value in encoding["forms"].items() if start <= line <= end}
        modes = {value["mode"] for value in rows.values()}
        mode = next(iter(modes)) if len(modes) == 1 else ("mixed" if modes else "plan9")
        component["encoding"] = {"kind": mode, "lines": sorted(rows)}
        if component.get("isa") == "sve":
            require(rows, "SVE operator did not contribute an encoded SVE instruction")
    base = "plan9_" + recipe["symbol"].lower()
    names = {"asm": base + "_arm64.s", "go": base + "_arm64.go", "test": base + "_arm64_test.go"}
    manifest = {
        k: recipe[k]
        for k in (
            "entry",
            "function_id",
            "symbol",
            "package",
            "candidate_id",
            "reference",
            "baseline",
            "dispatch",
            "host_evidence",
        )
    }
    manifest.update(
        schema_version=1,
        components=used,
        encoding=encoding,
        features=sorted(features),
        source_sha256=graph["source_sha256"],
        go_source_sha256=graph.get("go_source_sha256", {}),
        cpg_sha256=review["cpg_sha256"],
        recipe_sha256=emit.digest(args.recipe.read_bytes()),
        state="generated",
    )
    return write_bundle(args.output, {names[k]: v for k, v in parts.items()}, manifest)




def profile_triage(args):
    """四桶初筛：把迁移后的残余缺口按沉淀去向归类为机器可读 backlog。

    桶2/桶3 纯机器判定（coverage 审计缺档 + verify_entries 无收益候选）；
    桶1/桶4 产出证据与提示，待 agent 判断形状可否契约化。
    """
    matches = read(args.matches)
    coverage_doc = catalog()
    library_audit = coverage_doc["library"]["audit"] if "audit" in coverage_doc.get("library", {}) else coverage_doc["library"]
    results = read(args.results) if getattr(args, "results", None) else {"entries": []}

    # 桶2：已识别未生成 —— 算子库三档缺位 + no-*-implementation 义务
    missing_tiers = []
    for item in library_audit.get("operators", []):
        isas = set(item.get("implementations", {}).get("isas", []))
        missing = sorted({"scalar", "neon", "sve"} - isas)
        if missing:
            missing_tiers.append({"family": item["id"], "missing_isas": missing,
                                  "region_templates": item["implementations"].get("region_templates", 0)})
    impl_gaps = defaultdict(set)
    for m in matches["matches"]:
        for req in m.get("requirements", []):
            if req.startswith("no-") and req.endswith("-implementation"):
                impl_gaps[m.get("family", "?")].add(req)
    for family, reqs in sorted(impl_gaps.items()):
        missing_tiers.append({"family": family, "missing_isas": sorted(reqs),
                              "source": "match-obligations"})

    # 桶3：已生成无收益 —— verify_entries 判据（dominates 取反）
    withdrawn = []
    for entry in results.get("entries", []):
        for ident, row in entry.get("variants", {}).items():
            if row.get("role") == "baseline":
                continue
            measurements = row.get("measurements", {})
            effects = {w: v.get("effect") for w, v in measurements.items()}
            slower = [w for w, e in effects.items() if e == "slower"]
            faster = [w for w, e in effects.items() if e == "faster"]
            if slower or (measurements and not faster):
                withdrawn.append({"entry": entry.get("entry"), "package_dir": entry.get("package_dir"),
                                  "candidate": ident, "slower_workloads": slower,
                                  "faster_workloads": faster, "reason": row.get("reason")})

    # 桶1：新算子形状 —— no-operator-proof 的函数分组 + 原子提示
    shape_backlog = defaultdict(lambda: {"atom_hints": set(), "pending_gaps": 0})
    for g in matches.get("gaps", []):
        if g.get("status") == "pending" and str(g.get("reason", "")).startswith("no operator proof"):
            key = g["function_id"]
            shape_backlog[key]["pending_gaps"] += 1
    atoms_by_fn = defaultdict(set)
    for row in matches.get("atoms", []):
        ident = row.get("instruction_id") or ""
        fn = ident.rsplit("/b", 1)[0]
        for form in row.get("forms", []):
            for cid in form.get("corpus_ids", []):
                atoms_by_fn[fn].add(cid)
    for key in list(shape_backlog):
        shape_backlog[key]["atom_hints"] = sorted(atoms_by_fn.get(key, set()))[:8]

    # 桶4：疑似状态机 —— result-flow unresolved / 带未建模效果的函数
    state_machine = []
    seen = set()
    for g in matches.get("gaps", []):
        reason = str(g.get("reason", ""))
        if g.get("status") == "pending" and ("unresolved" in reason or "result flow" in reason):
            key = (g["function_id"], reason[:40])
            if key not in seen:
                seen.add(key)
                state_machine.append({"function_id": g["function_id"], "reason": reason,
                                      "family": g.get("family")})

    return {
        "schema_version": 1,
        "buckets": {
            "shape_backlog": [
                {"function_id": k, "pending_gaps": v["pending_gaps"], "atom_hints": v["atom_hints"],
                 "action": "待 agent 判断形状可否契约化，可则按 §5 入库"}
                for k, v in sorted(shape_backlog.items())
            ],
            "missing_tiers": missing_tiers,
            "withdrawn_candidates": withdrawn,
            "state_machine_candidates": state_machine,
        },
        "counts": {
            "shape_backlog": len(shape_backlog), "missing_tiers": len(missing_tiers),
            "withdrawn": len(withdrawn), "state_machine": len(state_machine),
        },
        "note": "桶1/桶4 需 agent 判断；桶2/桶3 为机器初筛，可直接入库/撤回",
    }


def library_diff(args):
    """Run both recognition engines over one CPG and report the differences.

    legacy mode keeps the historical recognizers and anchor recall; library
    mode routes migrated operator families through the declarative engine
    only. Differences on migrated families are the regression signal; run
    with --strict to fail on any difference.
    """
    legacy = match(args.cpg, args.proofs, engine_mode="legacy")
    library = match(args.cpg, args.proofs, engine_mode="library")
    index = lambda result: {m["id"]: m for m in result["matches"]}
    old, new = index(legacy), index(library)
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = []
    compared = ("family", "scope", "blocks", "instructions", "facts", "requirements", "status")
    for ident in sorted(set(old) & set(new)):
        fields = {
            key: {"legacy": old[ident].get(key), "library": new[ident].get(key)}
            for key in compared
            if old[ident].get(key) != new[ident].get(key)
        }
        if fields:
            changed.append({"id": ident, "fields": fields})

    def summary(ident, source):
        m = source[ident]
        return {
            "id": ident,
            "family": m.get("family"),
            "scope": m.get("scope"),
            "blocks": m.get("blocks"),
            "status": m.get("status"),
            "requirements": m.get("requirements"),
        }

    return {
        "schema_version": 1,
        "cpg_sha256": legacy["cpg_sha256"],
        "added": [summary(i, new) for i in added],
        "removed": [summary(i, old) for i in removed],
        "changed": changed,
        "counts": {
            "legacy": len(old),
            "library": len(new),
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
        },
    }


def test_subject(review, match_id):
    matches = {m["id"]: m for m in review["matches"]}
    selected = matches.get(match_id)
    require(selected and selected["status"] == "matched", "Select a proved source region")
    member_ids = selected.get("fusion", {}).get("members", [match_id])
    catalog = operators.catalog(include_tests=False)["families"]
    suites = read(ROOT / "optimizations/tests/cases.json")["suites"]
    keys = {k for suite in suites for k in (*suite["selectors"], *suite.get("requires", {}))}
    keys.update(k for suite in suites for case in suite["cases"] for k in case.get("requires", {}))
    keys.update(("min_elements", "max_elements", "length_multiple", "effects"))
    document = {
        "schema_version": 1,
        "function_id": selected["function_id"],
        "contract": {},
        "regions": [],
        "cpg_sha256": review["cpg_sha256"],
    }
    for ident in member_ids:
        member = matches[ident]
        facts = {**member.get("facts", {}), **catalog[member["family"]]["required"]}
        location = ", ".join(member["evidence"])
        subject = {
            "semantic_facts": {
                k: {"value": v, "evidence": location}
                for k, v in facts.items()
                if k in keys and type(v) in (str, int, bool)
            }
        }
        if member["scope"] == "function" and ident == match_id:
            document["contract"] = subject
        else:
            document["regions"].append({"id": ident, **subject})
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("coverage")
    triage = sub.add_parser("profile-triage")
    triage.add_argument("--matches", required=True, help="library-diff/match 输出的 matches.json")
    triage.add_argument("--results", help="plan9_verify_entries.py 的 results.json（桶3）")
    diff = sub.add_parser("library-diff")
    diff.add_argument("--cpg", type=Path, required=True)
    diff.add_argument("--proofs", type=Path)
    diff.add_argument("--strict", action="store_true", help="Exit 2 on any engine difference")
    for cmd in ("match", "test-subject", "generate"):
        p = sub.add_parser(cmd)
        p.add_argument("--cpg", type=Path, required=True)
        p.add_argument("--proofs", type=Path)
        if cmd != "generate":
            p.add_argument(
                "--engine",
                choices=("default", "legacy", "library"),
                default="default",
                help="default: engine first with recognizer fallback; library: migrated families are engine-only",
            )
        if cmd == "test-subject":
            p.add_argument("--match-id", required=True)
    p.add_argument("--source-root", type=Path, help="Relocated source tree from the same CPG revision")
    p.add_argument("--recipe", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--go", default="go")
    p.add_argument("--build-cwd", type=Path)
    p.add_argument("--asmflag", action="append")
    p.add_argument("--encoder")
    p.add_argument("--encoder-kind", choices=["llvm-mc", "clang"])
    p.add_argument("--cache-dir")
    args = parser.parse_args()
    try:
        if args.command == "coverage":
            result = catalog()
        elif args.command == "library-diff":
            result = library_diff(args)
        elif args.command == "profile-triage":
            result = profile_triage(args)
        elif args.command in ("match", "test-subject"):
            result = match(args.cpg, args.proofs, engine_mode=args.engine)
            if args.command == "test-subject":
                result = test_subject(result, args.match_id)
        else:
            result = generate(args)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if args.command == "library-diff" and args.strict:
            counts = result["counts"]
            if counts["added"] or counts["removed"] or counts["changed"]:
                parser.exit(2, f"library-diff: unexpected engine differences: {counts}\n")
    except (OSError, ValueError, KeyError, TypeError, emit.Plan9Error) as exc:
        parser.exit(2, f"Plan 9 {args.command}: {exc}\n")


if __name__ == "__main__":
    main()
