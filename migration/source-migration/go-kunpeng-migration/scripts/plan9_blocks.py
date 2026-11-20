#!/usr/bin/env python3
"""Discover, match and compose Plan 9 regions."""

import argparse
import json
from pathlib import Path
import re
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import plan9_templates as backend
from plan9_region_match import match_families, match_regions

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "source-migration-scan" / "scripts"))
from query_plan9_mapping import DEFAULT_CSV, load_records, lookup_result

DEFAULT_BLOCKS = SKILL / "assets" / "plan9-arm64" / "blocks"
SLOT = re.compile(r"^\s*// BLOCK: ([A-Za-z_][A-Za-z0-9_]*)\s*$")
REGISTER_BINDINGS = {"gpr": ["R" + str(i) for i in range(27) if i != 18],
                     "vector": ["V" + str(i) for i in range(32)],
                     "predicate": ["P" + str(i) for i in range(8)]}
INTEGER_LIMITS = {"uint": (0, (1 << 31) - 1), "offset": (-(1 << 31), (1 << 31) - 1)}
PARAMETER_TYPES = {*REGISTER_BINDINGS, *INTEGER_LIMITS, "label"}


def binding_contract():
    """The same binding vocabulary used by expand_block, for source-producing model jobs."""
    return {"register_bindings": REGISTER_BINDINGS, "default_integer_limits": INTEGER_LIMITS,
            "label": backend.IDENTIFIER.pattern,
            "bindings": "Supply exactly the listed parameter names. Integer parameters use JSON integers within "
                        "the template min/max (otherwise the defaults). Vector bindings use V names; the block "
                        "expander renders the corresponding GNU z register in SVE instructions.",
            "conditions_checked": "Map every condition key to its nonempty source/guard evidence.",
            "distinct": "Use nonaliasing registers within each declared distinct group.",
            "live_registers": "List actual registers whose values must survive this block. Outputs and clobbers "
                              "must be disjoint from that set. W/X/R aliases and F/V/Z aliases count as one register.",
            "live_flags": "Boolean; true only if the block must preserve live flags and declares flags=preserve."}


def fail(message):
    raise backend.Plan9Error(message, "invalid_block_contract")


def register_name(value):
    """Account for W/X and F/V/Z aliases in declared live-register checks."""
    if not isinstance(value, str):
        fail("Register names must be strings")
    match = re.fullmatch(r"([RWXFVZP])(\d+)", value.upper())
    if not match:
        fail("Invalid live register: " + value)
    family, number = match.groups()
    limit = 15 if family == "P" else 30 if family in "RWX" else 31
    if int(number) > limit:
        fail("Invalid live register: " + value)
    return ("R" if family in "RWX" else "V" if family in "FVZ" else "P") + str(int(number))


def load_catalog(root):
    catalog = backend.read_json(root / "index.json")
    if not isinstance(catalog, dict) or catalog.get("schema_version") != 1 or not isinstance(catalog.get("templates"), list):
        fail("Expected block schema_version=1 and templates array")
    corpus = load_records(DEFAULT_CSV)
    known_rules = {row["id"] for row in corpus}
    seen = set()
    for entry in catalog["templates"]:
        if not isinstance(entry, dict):
            fail("Each block catalog entry must be an object")
        identifier = entry.get("id", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", identifier) or identifier in seen:
            fail("Invalid or repeated template ID: " + identifier)
        seen.add(identifier)
        if entry.get("kind") not in ("rule", "block") or entry.get("flags") not in ("preserve", "clobber"):
            fail("Invalid kind or flags for " + identifier)
        backend.go_version(entry["min_go"])
        for field in ("corpus_ids", "keywords", "features", "inputs", "outputs", "clobbers"):
            if not isinstance(entry.get(field), list) or any(not isinstance(x, str) for x in entry[field]):
                fail("Expected string array " + field + " for " + identifier)
        if set(entry["corpus_ids"]) - known_rules or not (entry["corpus_ids"] or "region_match" in entry):
            fail("Missing corpus rules for " + identifier)
        params = entry.get("parameters")
        if not isinstance(params, dict) or not params:
            fail("Missing parameters for " + identifier)
        allowed = set(params)
        for name, spec in params.items():
            if not backend.IDENTIFIER.fullmatch(name) or not isinstance(spec, dict) or spec.get("type") not in PARAMETER_TYPES:
                fail("Invalid parameter definition in " + identifier)
            suffix = {"gpr": "_x", "vector": "_z", "predicate": "_p"}.get(spec["type"])
            if suffix:
                allowed.add(name + suffix)
            if spec["type"] == "gpr":
                allowed.add(name + "_w")
            if spec["type"] == "vector":
                allowed.update((name + "_d", name + "_f", name + "_s"))
        if set(entry["inputs"] + entry["outputs"] + entry["clobbers"]) - set(params):
            fail("Unknown input/output/clobber parameter for " + identifier)
        conditions = entry.get("conditions")
        if not isinstance(conditions, dict) or any(not isinstance(v, str) or not v.strip() for v in conditions.values()):
            fail("Invalid conditions for " + identifier)
        groups = entry.get("distinct", [])
        if not isinstance(groups, list) or any(not isinstance(group, list) or set(group) - set(params) for group in groups):
            fail("Invalid distinct groups for " + identifier)
        source = backend.asset_path(root, entry["file"]).read_text(encoding="utf-8")
        if set(backend.PLACEHOLDER.findall(source)) - allowed:
            fail("Unknown placeholders in " + identifier)
        if re.search(r"\b(?:WORD|DWORD)\s+\$", source):
            fail("Blocks must use SVE source markers rather than pre-encoded words")
        validation = entry.get("validation")
        if not isinstance(validation, dict) or validation.get("status") not in ("candidate", "functionally-validated"):
            fail("Invalid verification status for " + identifier)
    match_families(catalog)
    return catalog, corpus


def bind_value(name, spec, value):
    kind = spec["type"]
    if kind in INTEGER_LIMITS:
        lower, upper = INTEGER_LIMITS[kind]
        minimum, maximum = spec.get("min", lower), spec.get("max", upper)
        if type(value) is not int or not minimum <= value <= maximum:
            fail(f"{name} must be an integer in [{minimum}, {maximum}]")
        return str(value)
    if not isinstance(value, str):
        fail(name + " must be a string")
    if kind == "label":
        if not backend.IDENTIFIER.fullmatch(value):
            fail("Invalid label " + name)
        return value
    if re.fullmatch(r"[RVP]0\d+", value):
        fail("Register numbers must use canonical spelling")
    if value not in REGISTER_BINDINGS[kind]:
        fail("Invalid or reserved register for " + name + "; expected one of " + ", ".join(REGISTER_BINDINGS[kind]))
    return value


def expand_block(root, entry, instance):
    bindings = instance.get("bindings")
    if not isinstance(bindings, dict) or set(bindings) != set(entry["parameters"]):
        fail("Bindings must match parameters of " + entry["id"])
    values = {name: bind_value(name, spec, bindings[name]) for name, spec in entry["parameters"].items()}
    for group in entry.get("distinct", []):
        registers = [register_name(values[name]) for name in group]
        if len(set(registers)) != len(registers):
            fail("Conflicting bindings in " + entry["id"] + ": " + ", ".join(group))
    checked = instance.get("conditions_checked")
    if not isinstance(checked, dict) or set(checked) != set(entry["conditions"]):
        fail("Provide conditions_checked evidence for every condition of " + entry["id"])
    if any(not isinstance(value, str) or not value.strip() for value in checked.values()):
        fail("Condition evidence must be nonempty text")
    live = instance.get("live_registers")
    if not isinstance(live, list) or type(instance.get("live_flags")) is not bool:
        fail("Declare live_registers and live_flags for each block")
    writes = {register_name(values[name]) for name in entry["outputs"] + entry["clobbers"]
              if entry["parameters"][name]["type"] in ("gpr", "vector", "predicate")}
    conflict = writes.intersection(register_name(value) for value in live)
    if conflict:
        fail("Block overwrites protected live registers: " + ", ".join(sorted(conflict)))
    if instance["live_flags"] and entry["flags"] != "preserve":
        fail("Block overwrites live condition flags: " + entry["id"])
    for name, spec in entry["parameters"].items():
        value = values[name]
        if spec["type"] == "gpr":
            values[name + "_x"] = "x" + value[1:]
            values[name + "_w"] = "w" + value[1:]
        elif spec["type"] == "vector":
            values[name + "_z"] = "z" + value[1:]
            values[name + "_d"] = "d" + value[1:]
            values[name + "_s"] = "s" + value[1:]
            values[name + "_f"] = "F" + value[1:]
        elif spec["type"] == "predicate":
            values[name + "_p"] = value.lower()
    source = backend.asset_path(root, entry["file"]).read_text(encoding="utf-8")
    expanded = backend.PLACEHOLDER.sub(lambda match: values[match[1]], source)
    return expanded, {"id": instance["id"], "template_id": entry["id"], "corpus_ids": entry["corpus_ids"],
                      "bindings": bindings, "conditions_checked": checked, "live_registers": live,
                      "live_flags": instance["live_flags"], "source": instance.get("source"),
                      "template_sha256": backend.digest(backend.json_bytes(entry) + source.encode("utf-8")),
                      "rendered_sha256": backend.digest(expanded), "validation": backend.template_validation(entry["validation"])}


def candidate_contract(entry):
    """Return the catalog fields used to select, bind and verify a block for the current source."""
    fields = ("id", "kind", "semantic", "keywords", "corpus_ids", "min_go", "features",
              "parameters", "inputs", "outputs", "clobbers", "flags", "conditions", "distinct",
              "memory_effects", "region_match", "file")
    return backend.candidate_contract(entry, fields)


def search(catalog, corpus, args):
    selected = []
    for entry in catalog["templates"]:
        text = " ".join([entry["id"], entry["semantic"], *entry["keywords"]]).casefold()
        if any(token.casefold() not in text for token in args.query.split()):
            continue
        if args.kind and entry["kind"] != args.kind:
            continue
        if args.corpus_id and not set(args.corpus_id).issubset(entry["corpus_ids"]):
            continue
        if args.go_version and backend.go_version(args.go_version) < backend.go_version(entry["min_go"]):
            continue
        if args.feature is not None and not set(entry["features"]).issubset(args.feature):
            continue
        selected.append(entry)
    shown = [candidate_contract(entry) for entry in selected[:args.limit]]
    identifiers = {rule for entry in shown for rule in entry["corpus_ids"]}
    rules = [row for row in corpus if row["id"] in identifiers]
    return {"status": "candidates", "total": len(selected), "truncated": len(shown) < len(selected),
            "templates": shown, "corpus": lookup_result(corpus, rules, max(1, len(rules)))}


def assembly_fragment(source):
    """Canonicalize formatting and comments while preserving instructions and labels."""
    result = []
    for raw in source.splitlines():
        line = raw.partition("//")[0].split(None, 1)
        if line:
            result.append(line[0] + (" " + "".join(line[1].split()) if len(line) == 2 else ""))
    return "\n".join(result)


def write_outputs(destination, outputs):
    destination.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        for name, content in outputs.items():
            path = destination / name
            with path.open("x", encoding="utf-8") as stream:
                written.append(path)
                stream.write(content)
    except OSError:
        for path in written:
            path.unlink()
        raise
    return [str(path) for path in written]


def compose(root, catalog, corpus, args):
    if args.phase not in (4, 5):
        raise backend.Plan9Error("Composition is only allowed in phases 4 and 5", "phase_does_not_allow_generation")
    for value in (args.function, args.package):
        if not backend.IDENTIFIER.fullmatch(value) or value in backend.GO_KEYWORDS or value == "_":
            fail("Invalid Go identifier: " + value)
    recipe_path = Path(args.recipe).resolve()
    recipe = backend.read_json(recipe_path)
    if not isinstance(recipe, dict) or recipe.get("schema_version") != 1:
        fail("Expected recipe schema_version=1")
    backend.check_route(recipe.get("route"))
    instances = recipe.get("blocks")
    if not isinstance(instances, list):
        fail("Recipe requires a blocks array")
    by_id = {entry["id"]: entry for entry in catalog["templates"]}
    slots = set()
    for instance in instances:
        if not isinstance(instance, dict) or not backend.IDENTIFIER.fullmatch(instance.get("id", "")):
            fail("Each block instance needs an identifier")
        identifier = instance["id"]
        if identifier in slots or instance.get("template_id") not in by_id:
            fail("Repeated instance or unknown block template: " + identifier)
        slots.add(identifier)
    resource_plan = backend.generation_resource_plan(args, "compose", {
        "blocks": [instance["template_id"] for instance in instances],
    })
    sources = {}
    for role in ("asm", "go"):
        path = recipe_path.parent / recipe[role + "_source"]
        sources[role] = path.read_text(encoding="utf-8")
    if re.search(r"\b(?:WORD|DWORD)\s+\$", sources["asm"]):
        fail("Assembly skeleton must express encoded SVE instructions as source markers")
    fragments, records, features, required_versions = {}, [], set(), []
    for instance in instances:
        identifier = instance["id"]
        entry = by_id[instance["template_id"]]
        fragments[identifier], record = expand_block(root, entry, instance)
        records.append(record)
        features.update(entry["features"])
        required_versions.append(entry["min_go"])
    positions, lines = {}, []
    for line in sources["asm"].splitlines():
        slot = SLOT.fullmatch(line)
        if slot:
            identifier = slot[1]
            if identifier in positions or identifier not in fragments:
                fail("Repeated or unknown block slot: " + identifier)
            expanded = fragments[identifier].rstrip("\n").splitlines()
            positions[identifier] = (len(lines) + 1, len(lines) + len(expanded))
            lines.extend(expanded)
        else:
            lines.append(line)
    if positions.keys() != fragments.keys():
        fail("Every block instance must occupy exactly one skeleton slot")
    assembly = "\n".join(lines) + "\n"
    labels = set()
    for line in assembly.splitlines():
        if re.match(r"^\s*TEXT\s", line):
            labels.clear()
        label = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*):", line)
        if label:
            if label[1] in labels:
                fail("Composed function contains duplicate label: " + label[1])
            labels.add(label[1])
        if backend.SVE_MARKER.fullmatch(line):
            features.add("sve")
    if not instances:
        scalar_loop = recipe.get("model_scope") in ("complete_loop", "loop_block") and not features
        if not scalar_loop and ("sve" not in features or "sve" not in (args.feature or [])):
            fail("A composition without blocks requires SVE source markers and --feature sve")
        if not args.go_version:
            fail("Specify the project --go-version for a composition without templates")
    if args.feature is not None and not features.issubset(args.feature):
        fail("Requested hardware features do not cover the composed assembly")
    texts = {"asm": assembly, "go": sources["go"]}
    for role, source in texts.items():
        texts[role] = source.replace("{{PACKAGE}}", args.package).replace("{{FUNCTION}}", args.function)
        if backend.PLACEHOLDER.search(texts[role]):
            fail("Unexpanded placeholder in " + role)
    item = {"min_go": max(required_versions, key=backend.go_version, default=args.go_version)}
    # Existing replay records and WORD authorizations bind the complete catalog evidence in this digest.
    identity_records = [{**record, "validation": by_id[record["template_id"]]["validation"]} for record in records]
    identity = backend.digest(backend.json_bytes({"recipe": recipe, "blocks": identity_records, "sources": sources}))
    assembly_context = backend.assembler_context(args)
    callable_proof = None
    if "model_callable" in recipe:
        from plan9_callable import bind_callable

        original = recipe["model_callable"]["source_symbol"]
        texts["asm"], texts["go"], seen = bind_callable(texts["asm"], texts["go"], args.package,
                args.function, assembly_context[0]["path"], source_symbol=original,
                check_frame=recipe.get("model_frame_operands") == 1)
        callable_proof = {"source_symbol": original, "returned_symbol": seen,
                          "function": args.function, "package": args.package}
        if recipe.get("model_frame_operands") == 1:
            callable_proof["frame_operands"] = 1
        if recipe.get("model_frame_writes") == 1:
            callable_proof["frame_writes"] = 1
    texts["asm"], encoding, authorization = backend.encode_assembly(texts["asm"], item, args, identity, assembly_context)
    obj_symbol = backend.final_assembly(texts["asm"], item, args, assembly_context, encoding,
                                        callable_name=args.function if callable_proof else None,
                                        slot_spans=positions if callable_proof else None,
                                        protect_frame=bool(callable_proof and recipe.get("model_frame_writes") == 1))
    final_lines = texts["asm"].splitlines()
    for record in records:
        first, last = positions[record["id"]]
        record["emitted"] = {"first_line": first, "last_line": last,
                             "sha256": backend.digest(assembly_fragment("\n".join(final_lines[first - 1:last])))}
    identifiers = {identifier for record in records for identifier in record["corpus_ids"]}
    rules = [row for row in corpus if row["id"] in identifiers]
    manifest = {"schema_version": 1, "status": "candidate", "route": "plan9", "phase": args.phase,
                "scope": args.scope, "composition_sha256": identity, "recipe_sha256": backend.digest(recipe_path.read_bytes()),
                "source_hashes": {role: backend.digest(source) for role, source in sources.items()}, "blocks": records,
                "corpus_sha256": backend.digest(DEFAULT_CSV.read_bytes()), "corpus": lookup_result(corpus, rules, len(rules)),
                "model_analysis": recipe.get("model_analysis"), "go": assembly_context[0], "encoding": encoding,
                "word_authorization": authorization, "features": sorted(features),
                "validation": {"assembly": "passed", "contracts": "bindings checked; semantic evidence supplied by caller",
                               "required": ["project build/link and asmdecl", "whole-function differential and boundary tests",
                                            "runtime CPU dispatch", "target performance comparison"]}}
    if resource_plan is not None:
        manifest["resource_plan"] = resource_plan
    if callable_proof:
        manifest["callable"] = {**callable_proof, "object_text": obj_symbol}
    name = args.function.lower()
    if name.startswith("_"):
        name = "plan9" + name
    outputs = {name + "_arm64.s": texts["asm"], name + "_arm64.go": texts["go"]}
    manifest["outputs"] = {filename: backend.digest(source) for filename, source in outputs.items()}
    outputs[name + "_plan9_manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    written = write_outputs(Path(args.output).resolve(), outputs)
    result = {"status": "candidate_generated", "blocks": len(records), "files_written": written,
              "encoding_mode": encoding["mode"] if encoding else "plan9"}
    if resource_plan is not None:
        result["resource_plan"] = resource_plan
    return result


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, default=DEFAULT_BLOCKS)
    commands = parser.add_subparsers(dest="command", required=True)
    query = commands.add_parser("search")
    query.add_argument("query", nargs="?", default="")
    query.add_argument("--kind", choices=("rule", "block"))
    query.add_argument("--corpus-id", action="append")
    query.add_argument("--limit", type=int, default=10)
    query.add_argument("--go-version")
    query.add_argument("--feature", action="append")
    commands.add_parser("validate")
    scope = commands.add_parser("scope", help="show reachable blocks and loop hints from a TEXT entry")
    discover = commands.add_parser("discover", help="propose regions for semantic review")
    analyze = commands.add_parser("analyze", help="match isolated kernels using CFG-derived facts")
    analyze.add_argument("--cfg", type=Path, required=True)
    analyze.add_argument("--project-root", type=Path, required=True)
    analyze.add_argument("--function", help="exact CFG function ID (default: all functions)")
    analyze.add_argument("--features", nargs="*", help="complete set of confirmed target ISA features")
    analyze.add_argument("--go-version")
    match = commands.add_parser("match", help="match reviewed region facts against the existing block catalog")
    candidate = commands.add_parser("candidate", help="generate a guarded SVE kernel for one reviewed region")
    for command in (scope, discover, match, candidate):
        command.add_argument("--cfg", type=Path, required=True)
        selector = "--source-function" if command is candidate else "--function"
        command.add_argument(selector, required=True, help="exact CFG function ID")
        command.add_argument("--follow-direct", action="store_true", help="follow resolvable direct symbolic edges")
    match.add_argument("--regions", type=Path, action="append", required=True, help="reviewed semantics record")
    candidate_inputs = candidate.add_mutually_exclusive_group(required=True)
    candidate_inputs.add_argument("--regions", type=Path, action="append", help="reviewed semantics record")
    candidate_inputs.add_argument("--auto-region", action="store_true", help="generate only the isolated kernel from CFG proof")
    candidate.add_argument("--project-root", type=Path, help="assembly source root for --auto-region")
    match.add_argument("--features", nargs="*", help="complete set of confirmed target ISA features")
    match.add_argument("--go-version")
    candidate.add_argument("--region", required=True, help="reviewed region or automatic proposal ID")
    candidate.add_argument("--template-id", help="Select this eligible block template from the reviewed region")
    generate = commands.add_parser("compose")
    generate.add_argument("--recipe", required=True)
    for command in (generate, candidate):
        for field in ("output", "package", "function"):
            command.add_argument("--" + field, required=True)
        command.add_argument("--phase", type=int, required=True)
        command.add_argument("--resource-plan", help="Reviewed resource plan for this migration candidate")
        command.add_argument("--scope")
        command.add_argument("--decisions")
        command.add_argument("--encoding", choices=("auto", "native", "word"), default="auto")
        command.add_argument("--encoder")
        command.add_argument("--encoder-kind", choices=("clang", "llvm-mc"))
        command.add_argument("--cache-dir")
        command.add_argument("--sve-dialect")
        command.add_argument("--go-version", required=command is candidate)
        command.add_argument("--toolchain-flavor")
        command.add_argument("--feature", action="append")
        backend.add_build_context(command)
    for command in commands.choices.values():
        command.add_argument("--route", default="plan9")
    return parser


def main():
    parser = make_parser()
    args = parser.parse_args()
    for name in ("features", "feature"):
        if hasattr(args, name):
            setattr(args, name, backend.hardware_features(getattr(args, name)))
    if getattr(args, "auto_region", False) and not args.project_root:
        parser.error("--auto-region requires --project-root for source verification")
    try:
        backend.check_route(args.route)
        root = args.assets.resolve()
        if args.command in ("scope", "discover", "analyze", "match", "candidate"):
            from plan9_region_scope import trace_scope

            cfg = backend.read_json(args.cfg)
            selector = args.source_function if args.command == "candidate" else args.function
            if args.command == "analyze" and not selector:
                scopes = [trace_scope(cfg, item["id"]) for item in cfg["functions"]]
                scope = {"functions": [function for single in scopes for function in single["functions"]]}
            else:
                scope = trace_scope(cfg, selector, follow_direct=getattr(args, "follow_direct", False))
            if args.command == "scope":
                result = scope
            elif args.command == "discover":
                from plan9_region_discovery import discover_regions

                result = discover_regions(cfg, scope)
            else:
                catalog, corpus = load_catalog(root)
                features = args.feature if args.command == "candidate" else args.features
                if args.command == "analyze" or getattr(args, "auto_region", False):
                    from plan9_region_analysis import analyze_regions, check_sources

                    check_sources(cfg, scope["functions"], args.project_root)
                    result = analyze_regions(catalog, cfg, scope, features=features, version=args.go_version)
                    if args.command == "candidate":
                        args.regions = []
                        proof = next((item for item in result["regions"]
                                      if item["kernel_match"]["function_id"] == args.source_function
                                      and item["kernel_match"]["region_id"] == args.region), None)
                        args.automatic_region_proof = proof
                        result = {"regions": [proof["kernel_match"]] if proof else []}
                else:
                    records = [backend.read_json(path) for path in args.regions]
                    result = match_regions(catalog, cfg, scope, records, features=features, version=args.go_version)
                if args.command == "candidate":
                    from plan9_candidate import generate_candidate

                    result = generate_candidate(args, catalog, result, lambda parsed: compose(root, catalog, corpus, parsed))
        else:
            catalog, corpus = load_catalog(root)
            if args.command == "search":
                if args.limit <= 0:
                    fail("Search limit must be positive")
                result = search(catalog, corpus, args)
            elif args.command == "validate":
                result = {"status": "catalog_valid", "templates": len(catalog["templates"]), "corpus_records": len(corpus)}
            else:
                result = compose(root, catalog, corpus, args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (backend.Plan9Error, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "error", "code": getattr(exc, "code", "invalid_block_contract"),
                          "message": str(exc), **getattr(exc, "details", {})}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
