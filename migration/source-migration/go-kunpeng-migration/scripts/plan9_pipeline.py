#!/usr/bin/env python3
"""Inventory, match and emit ordinary Plan 9 candidates from the stage 4 graph."""

import argparse
import json
from pathlib import Path
import re
import sys
import tempfile

import plan9_atoms as atoms
import plan9_operators as operators
from plan9_bindings import expand_block
import plan9_emit as emit

ROOT = emit.DEFAULT_ASSETS
SLOT = re.compile(r"\s*// BLOCK: ([A-Za-z_]\w*)\s*")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def catalog():
    functions = emit.load_index(ROOT)["templates"]
    blocks = read(ROOT / "blocks/index.json")["templates"]
    suites = read(ROOT / "tests/cases.json")["suites"]
    library = operators.catalog()
    families = library["families"]
    rule_for = {t["id"]: key for key, family in families.items() for t in family["templates"]}
    return {
        "schema_version": 1,
        "operators": library,
        "atoms": atoms.coverage(),
        "functions": [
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
        "blocks": [
            {
                "id": b["id"],
                "kind": b["kind"],
                "region_match": b.get("region_match"),
                "file": b["file"],
                "rule": rule_for.get(b["id"]),
                "role": "atomic-expansion" if b["kind"] == "rule" else "region",
                "corpus_ids": b["corpus_ids"],
            }
            for b in blocks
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


def match(cpg_path, proofs_path):
    graph = read(cpg_path)
    require(graph.get("schema_version") == 1, "Unsupported CPG schema")
    atom_rows = []
    from plan9_atoms_sequences import SEQUENCES

    sequence_starts = {op for row in SEQUENCES for op in row.steps[0][0].split("|")}
    sequence_starts.update({"REP", "REPN", "BYTE", "LONG", "WORD"})
    consumers = {}
    for edge in graph.get("edges", []):
        if edge["kind"] == "reaching_def" and edge["value"] in {"CF", "OF", "SF", "ZF", "PF", "AF"}:
            consumers.setdefault(edge["from"], {}).setdefault(edge["value"], []).append(edge["to"])

    def graph_evidence(nodes):
        return [
            {
                **{key: n.get(key, []) for key in ("reads", "writes", "memory", "undefined_flags", "gaps")},
                "instruction_id": n["id"],
                "flag_consumers": consumers.get(n["id"], {}),
            }
            for n in nodes
        ]

    for fn in graph["functions"]:
        if fn["goarch"] != "amd64":
            continue
        blocks = {b["id"]: b for b in fn["blocks"] if b.get("reachable")}
        node_blocks = {i["id"]: k for k, b in blocks.items() for i in b["instructions"]}
        incoming = {key: [] for key in blocks}
        outgoing = {key: [] for key in blocks}
        for edge in fn["edges"]:
            if edge["from"] in blocks:
                outgoing[edge["from"]].append(edge)
                if edge.get("to") in blocks:
                    incoming[edge["to"]].append(edge)
        for block in blocks.values():
            instructions = block["instructions"]
            for i, ins in enumerate(instructions):
                previous = (
                    [instructions[i - 1]]
                    if i
                    else [blocks[e["from"]]["instructions"][-1] for e in incoming[block["id"]]]
                )
                prefixed = any(x["op"] in ("LOCK", "REP", "REPN", "REPNE", "REPE") for x in previous)
                choices = [] if prefixed else site_forms(
                    atoms.match_instruction(ins["op"], ins["args"], operands=ins.get("operands"))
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
                if prefixed or ins["op"] not in sequence_starts:
                    continue
                window = [ins]
                block_id, offset = block["id"], i
                while len(window) < 6:
                    here = blocks[block_id]["instructions"]
                    if offset + 1 < len(here):
                        offset += 1
                    else:
                        next_edges = [e for e in outgoing[block_id] if e["kind"] in ("next", "fallthrough")]
                        if len(next_edges) != 1 or here[-1]["op"] in ("CALL", "CALLQ"):
                            break
                        successor = next_edges[0].get("to")
                        if successor not in blocks or len(incoming[successor]) != 1:
                            break
                        block_id, offset = successor, 0
                    nxt = blocks[block_id]["instructions"][offset]
                    if any(nxt["id"] == x["id"] for x in window):
                        break
                    window.append(nxt)
                    forms = site_forms(atoms.match_sequence(window))
                    if forms and any("join_is_next_instruction" in f["requires"] for f in forms):
                        # The false arm writes the sentinel; the true arm must join
                        # immediately after this write on the same continuation.
                        arm = node_blocks[window[-2]["id"]]
                        targets = [e.get("to") for e in outgoing[arm] if e["kind"] == "taken"]
                        joins = [e.get("to") for e in outgoing[block_id] if e["kind"] == "next"]
                        if (
                            offset + 1 != len(blocks[block_id]["instructions"])
                            or not targets
                            or targets != joins
                        ):
                            forms = [f for f in forms if "join_is_next_instruction" not in f["requires"]]
                    if forms:
                        nxt.setdefault("atomic_sequences", []).extend(f["rule_id"] for f in forms)
                        atom_rows.append(
                            {
                                "function_id": fn["id"],
                                "instruction_ids": [x["id"] for x in window],
                                "instructions": [{"op": x["op"], "args": x["args"]} for x in window],
                                "forms": forms,
                                "source_effects": graph_evidence(window),
                            }
                        )
    matches = operators.match(graph, read(proofs_path) if proofs_path else None)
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
                {"instructions": row["instruction_ids"], "forms": row["forms"]} for row in sequences
            ]
    return matches


def evidence(data, keys):
    require(
        isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k].strip() for k in keys),
        "Missing evidence for " + ", ".join(keys),
    )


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
    funcs = {f["id"]: f for f in emit.load_index(ROOT, check_files=False)["templates"]}
    blocks = {b["id"]: b for b in read(ROOT / "blocks/index.json")["templates"]}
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
        tid = component.get("template_id")
        mid = component.get("match_id")
        m = choices.get(mid)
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
            }
        elif "instruction_ids" in component:
            ids = tuple(component["instruction_ids"])
            ins = sequences[ids]
            rid = component["rule_id"]
            require(
                not protected.intersection(ids) and any(x["rule_id"] == rid for x in ins["forms"]),
                f"Unmatched or overlapping source sequence {rid}",
            )
            protected.update(ids)
            body = atoms.emit_sequence(rid, ins["instructions"], component["bindings"], component["evidence"])
            details = {
                "kind": "atom",
                "rule_id": rid,
                "instructions": ids,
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
                rid, ins["op"], ins["args"], component["bindings"], component["evidence"],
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
            whole = emit.load_template(ROOT, item)
        elif tid in blocks:
            item = blocks[tid]
            body, details["binding"] = expand_block(ROOT / "blocks", item, component)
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


def test_subject(review, match_id):
    matches = {m["id"]: m for m in review["matches"]}
    selected = matches.get(match_id)
    require(selected and selected["status"] == "matched", "Select a proved source region")
    member_ids = selected.get("fusion", {}).get("members", [match_id])
    catalog = operators.catalog(include_tests=False)["families"]
    suites = read(ROOT / "tests/cases.json")["suites"]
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
    for cmd in ("match", "test-subject", "generate"):
        p = sub.add_parser(cmd)
        p.add_argument("--cpg", type=Path, required=True)
        p.add_argument("--proofs", type=Path)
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
        elif args.command in ("match", "test-subject"):
            result = match(args.cpg, args.proofs)
            if args.command == "test-subject":
                result = test_subject(result, args.match_id)
        else:
            result = generate(args)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, emit.Plan9Error) as exc:
        parser.exit(2, f"Plan 9 {args.command}: {exc}\n")


if __name__ == "__main__":
    main()
