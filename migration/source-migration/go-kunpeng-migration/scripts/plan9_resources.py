"""Resource inspection, generation authorization and integration evidence for Plan 9."""

import hashlib
import json
from collections import Counter
from pathlib import Path
import re
import time
from types import SimpleNamespace

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json
from plan9_block_facts import GPR, XMM, operand

SKILL = Path(__file__).resolve().parents[1]
CLASSES = ("templates", "blocks", "mappings")
STATUSES = {"use", "reference", "miss", "inapplicable", "gap"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
TEXT = re.compile(r"^[ \t]*TEXT\s+([^\s,]+)\s*\(SB\)", re.M)
INSTRUCTION = re.compile(r"^[A-Z][A-Z0-9]*\b")
# These exact, hardware-native forms can be audited in the integrated source.
RULE_OPCODES = {("V45", "CRC32L"): "CRC32CW", ("S57", "SHRXQ"): "LSR"}
# Each executable rule covers named source forms; related corpus parents are guidance.
RULE_FORMS = {
    "crc32c-word": {"V45": ("CRC32L",)},
    "lea-indexed": {"S20": ("LEAQ",)},
    "branch-signed-greater": {"S34": ("CMPQ",)},
    "shift-right-u64": {"S57": ("SHRXQ",)},
    "trailing-zero-u64": {"S49": ("BSFQ",)},
    "zero-high-u64": {"S59": ("BZHIQ",)},
    "increment-u32": {"S145": ("ADDL", "INCL")},
    "zero-extend-u32": {"S05": ("MOVL",), "S146": ("MOVLQZX",)},
    "mul-even-u32-to-u64": {"V128": ("VPMULUDQ",)},
}
# Require a recorded alternative for forms whose source expression matches directly.
DIRECT_RULES = {"crc32c-word", "lea-indexed", "shift-right-u64", "zero-extend-u32"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise WorkspaceError("Invalid plan/task/candidate identifier")
    return value


def require_reason(item):
    if not isinstance(item.get("reason"), str) or not item["reason"].strip():
        raise WorkspaceError("An evidence-backed disposition requires a reason")


def artifact(workspace, output, data):
    path = workspace.fresh_path(output)
    if (path == workspace.repo or workspace.repo in path.parents
            or any((parent / ".git").exists()
                   for parent in path.parents if workspace.root in parent.parents)):
        raise WorkspaceError("Keep resource evidence outside project repositories")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)
    return ref(workspace, path)


def task_context(workspace, task_ref, task_id):
    from plan9_tasks import validate_plan

    path = verify_ref(workspace, task_ref)
    plan = validate_plan(workspace, path)
    task = next((entry for entry in plan["tasks"] if entry["id"] == task_id), None)
    if task is None:
        raise WorkspaceError(f"No scheduled Plan 9 task: {task_id}")
    functions = {entry["id"]: entry for entry in plan["functions"]}
    return plan, task, functions


def symbol_text(content, symbol):
    name = symbol.removesuffix("(SB)")
    matches = list(TEXT.finditer(content))
    for index, match in enumerate(matches):
        if match.group(1) == name or match.group(1).lstrip("·") == name.lstrip("·"):
            limit = matches[index + 1].start() if index + 1 < len(matches) else len(content)
            return content.count("\n", 0, match.start()) + 1, content[match.start():limit].splitlines()
    raise WorkspaceError(f"Assembly symbol missing: {symbol}")


def source_instructions(content, symbol):
    start, lines = symbol_text(content, symbol)
    result = {}
    for number, raw in enumerate(lines[1:], start + 1):
        code = raw.split("//", 1)[0].strip()
        if ":" in code:
            label, rest = code.split(":", 1)
            if re.fullmatch(r"[.\w]+", label):
                code = rest.strip()
        if INSTRUCTION.match(code):
            result[number] = code
    return result


def source_form(rule, corpus_id, positions, by_line):
    """Conservative executable subset. Conditions and bindings still require review."""
    position, *following = positions
    text = by_line[str(position)]
    parts = text.split(None, 1)
    op = parts[0]
    ops = RULE_FORMS.get(rule, {}).get(corpus_id, ())
    if op not in ops or len(parts) != 2:
        return False
    args = [arg.strip() for arg in parts[1].split(",")]
    if rule == "branch-signed-greater":
        if len(following) != 1 or following[0] != next(
                (n for n in sorted(map(int, by_line)) if n > position), None):
            return False
        return (len(args) == 2 and all(GPR.fullmatch(arg) for arg in args)
                and re.fullmatch(r"J(?:G|GT|NLE)\s+[.\w]+", by_line[str(following[0])]) is not None)
    if following:
        return False
    if rule == "lea-indexed":
        if len(args) != 2 or not GPR.fullmatch(args[1]):
            return False
        source = operand(args[0])
        return source["kind"] == "mem" and (
            source["address"]["base"] is not None and GPR.fullmatch(source["address"]["base"])
            and source["address"]["index"] is not None and source["address"]["symbol"] is None
            and -(1 << 31) <= source["address"]["displacement"] < 1 << 31
        )
    if rule == "increment-u32":
        previous = next((n for n in sorted(map(int, by_line), reverse=True) if n < position), None)
        if previous is not None and by_line[str(previous)].split()[0] == "LOCK":
            return False
        if op == "ADDL" and (len(args) != 2 or operand(args[0]) != {"kind": "imm", "value": 1}):
            return False
        address = operand(args[-1])
        return (len(args) == (2 if op == "ADDL" else 1) and address["kind"] == "mem"
                and address["address"]["base"] not in (None, "FP", "SB", "pseudo-SP")
                and address["address"]["symbol"] is None)
    count = 3 if rule in {"shift-right-u64", "zero-high-u64", "mul-even-u32-to-u64"} else 2
    register = XMM if rule == "mul-even-u32-to-u64" else GPR
    return len(args) == count and all(register.fullmatch(arg) for arg in args)


def source_forms(positions, observation):
    return [{"line": line, "text": observation["instructions"][str(line)]} for line in positions]


def verify_rule_immediates(rule, forms, bindings):
    if rule == "lea-indexed":
        source = forms[0]["text"].split(None, 1)[1].split(",")[0].strip()
        address = operand(source)["address"]
        if bindings["shift"] != address["scale"].bit_length() - 1 or bindings["offset"] != address["displacement"]:
            raise WorkspaceError("LEAQ shift and displacement bindings must preserve the source address")


def inspect_inputs(workspace, spec, task_plan, source, request, cfg_ref):
    source_file = source["file"]
    original = workspace.git_bytes("cat-file", "blob", f"{spec['parent_tree']}:{source_file}")
    checked_out = workspace.path(workspace.repo / source_file)
    checked_out.relative_to(workspace.repo)
    live = checked_out.read_bytes()
    if live.replace(b"\r\n", b"\n") != original.replace(b"\r\n", b"\n"):
        raise WorkspaceError(f"Inspect the frozen candidate tree, not changed source: {source_file}")
    if not isinstance(request["query"], str) or not request["query"].strip():
        raise WorkspaceError("Expected a function contract query")
    selectors = request.get("region_queries", [])
    if not isinstance(selectors, list) or any(not isinstance(x, str) or not x.strip() for x in selectors):
        raise WorkspaceError("region_queries must contain nonempty contract terms")
    asmflags = request.get("asmflags", task_plan["build_context"].get("asmflags", []))
    if not isinstance(asmflags, list) or any(not isinstance(arg, str) for arg in asmflags):
        raise WorkspaceError("asmflags must contain the actual package assembler arguments")
    return live, {
        "source_sha256": digest(original), "live_sha256": digest(live),
        "id": source["id"], "file": source_file, "symbol": source["symbol"], "goarch": source["goarch"],
        "cfg": cfg_ref, "build_context": task_plan["build_context"], "toolchain": spec["toolchain"],
        "asmflags": asmflags,
        "go_version": spec["go_version"], "features": spec["features"],
        "query": request["query"], "abi": request.get("abi", "ABI0"), "signature": request.get("signature"),
        "region_queries": selectors, "cfg_gap": request.get("cfg_gap"),
    }


def region_match(workspace, request, graph, scope, catalog, features, version, prior):
    from plan9_region_match import match_regions

    semantics = request.get("semantics")
    if not semantics:
        return None
    current = read_json(verify_ref(workspace, semantics))
    if not scope:
        return None
    previous = {}
    if prior and prior.get("semantics") and prior["match"]:
        old = read_json(verify_ref(workspace, prior["semantics"]))
        results = {item["region_id"]: item for item in prior["match"]["regions"]}
        previous = {(old["function_id"], region["id"]): (region, results[region["id"]])
                    for region in old["regions"]}
    return match_regions(catalog, graph, scope, [current], features=features,
                         version=version, previous=previous)


def collect_function(workspace, source, live, context, graph, cfg_data, request, catalog, previous):
    import plan9_blocks as blocks
    import plan9_templates as templates
    from plan9_block_facts import run as block_facts
    from plan9_region_discovery import discover_regions
    from plan9_region_scope import trace_scope

    features, go_version = context["features"], context["go_version"]
    block_catalog, corpus, index, mnemonics = catalog
    selectors = context["region_queries"]
    semantics = request.get("semantics")
    reused = previous and previous.get("context") == context
    if reused:
        result = previous.copy()
        if result["facts"]:
            verify_ref(workspace, result["facts"])
    else:
        scope = facts = discovery = None
        parsed = source_instructions(live.decode("utf-8"), source["symbol"])
        instructions = parsed
        function = next((entry for entry in graph["functions"] if entry["id"] == source["id"]), None) if graph else None
        if function and graph["source_sha256"].get(source["file"]) == context["live_sha256"]:
            scope = trace_scope(graph, source["id"])
            discovery = discover_regions(graph, scope)
            scoped = scope["functions"][0]
            instructions = {entry["line"]: entry["text"] for block in scoped["blocks"] for entry in block["instructions"]}
            if scoped["gaps"]:
                # A partial graph only proves the visited blocks. Keep other source forms visible.
                instructions = {**parsed, **instructions}
            key = digest(templates.json_bytes([source["id"], context["cfg"]["sha256"], context["live_sha256"],
                                              sha256_file(SKILL / "scripts/plan9_block_facts.py")]))
            path = workspace.path(f"asm_graph/semantics/{key}.facts.json")
            found = block_facts(SimpleNamespace(cfg=workspace.path(context["cfg"]["path"]), function=source["id"],
                                                project_root=workspace.repo, work_dir=workspace.root),
                                cfg_data=cfg_data, cfg=graph, output=path)
            facts = ref(workspace, found["facts"])
        template_search = templates.search(index, SimpleNamespace(
            query=context["query"], abi=context["abi"], signature=context["signature"],
            go_version=go_version, feature=features,
        ))
        block_results = [blocks.search(block_catalog, corpus, SimpleNamespace(
            query=term, kind="block", corpus_id=None, go_version=go_version, feature=features, limit=len(block_catalog["templates"]),
        )) for term in selectors]
        observation = {"instructions": {str(line): text for line, text in sorted(instructions.items())},
                       "goarch": source["goarch"]}
        mapping_results, rules = inspect_mappings(observation, block_catalog, corpus, mnemonics, features, go_version)
        result = {
            **observation, "id": source["id"], "file": source["file"], "symbol": source["symbol"],
            "source_sha256": context["source_sha256"], "query": context["query"], "scope": scope,
            "facts": facts, "cfg_gap": context["cfg_gap"], "discovery": discovery, "context": context,
            "templates": template_search, "blocks": block_results, "mappings": mapping_results,
            "executable_rules": rules,
        }
    scope = result["scope"]
    if scope is None:
        require_reason({"reason": context["cfg_gap"]})
        if not selectors:
            raise WorkspaceError("A CFG fallback requires source-based region queries")
    elif not semantics and not selectors:
        raise WorkspaceError("Provide reviewed regions or explicit source-based block queries")
    result["match"] = region_match(workspace, request, graph, scope, block_catalog, features,
                                   go_version, previous if reused else None)
    result["semantics"] = semantics
    return result, bool(reused)


def inspect(workspace, spec_path, output):
    import plan9_blocks as blocks
    import plan9_templates as templates
    from plan9_tasks import require_active_plan
    from query_plan9_mapping import MNEMONIC_INDEX_NAME, load_mnemonic_index

    started = time.monotonic()
    spec = read_json(workspace.path(spec_path))
    if spec.get("schema_version") != 1:
        raise WorkspaceError("Expected resource inspection version 1")
    require_active_plan(workspace, spec["task_plan"])
    task_plan, task, functions = task_context(workspace, spec["task_plan"], spec["task_id"])
    requests = spec["functions"]
    ids = [request["id"] for request in requests]
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(task["functions"]):
        raise WorkspaceError("Inspect one or more distinct functions owned by the task")
    spec["parent_tree"] = workspace.tree(spec["parent_tree"])
    spec["features"] = sorted(set(spec.get("features", [])))
    spec["toolchain"], _, _, _ = templates.assembler_context(SimpleNamespace(
        go=task_plan["build_context"]["go"], build_cwd=workspace.repo,
        asmflag=task_plan["build_context"].get("asmflags", []),
    ))
    version = re.search(r"\bgo(\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?)\b", spec["toolchain"]["version"])
    requested = str(spec["go_version"]).removeprefix("go")
    actual = version[1] if version else ""
    minor_match = actual and re.fullmatch(r"\d+\.\d+", requested) and (
        templates.go_version(actual)[:2] == templates.go_version(requested)[:2])
    if actual != requested and not minor_match:
        raise WorkspaceError("Inspected Go version differs from the locked project toolchain")
    cfg_ref = task_plan.get("cfg")
    if not cfg_ref:
        handoff = read_json(verify_ref(workspace, task_plan["handoff"]))
        cfg_ref = handoff.get("cfg")
    cfg_data = verify_ref(workspace, cfg_ref).read_bytes() if cfg_ref else None
    graph = json.loads(cfg_data) if cfg_data else None
    block_catalog, corpus = blocks.load_catalog(blocks.DEFAULT_BLOCKS)
    mnemonics = load_mnemonic_index(blocks.DEFAULT_CSV.with_name(MNEMONIC_INDEX_NAME), corpus)
    catalog = block_catalog, corpus, templates.load_index(templates.DEFAULT_ASSETS), mnemonics
    identity = catalog_identity()
    previous = {}
    if spec.get("reuse"):
        reused = read_json(verify_ref(workspace, spec["reuse"]))
        if reused["catalog"] == identity and reused["base_commit"] == task_plan["base_commit"]:
            previous = {item["id"]: item for item in reused["functions"]}
    data = {"schema_version": 1, "task_plan": spec["task_plan"], "task_id": task["id"],
            "base_commit": task_plan["base_commit"], "parent_tree": spec["parent_tree"],
            "go_version": spec["go_version"], "features": spec["features"], "catalog": identity,
            "toolchain": spec["toolchain"],
            "functions": [], "reused_functions": []}
    for item in requests:
        source = functions[item["id"]]
        live, context = inspect_inputs(workspace, spec, task_plan, source, item, cfg_ref)
        observed, reused = collect_function(workspace, source, live, context, graph, cfg_data, item,
                                            catalog, previous.get(source["id"]))
        data["functions"].append(observed)
        if reused:
            data["reused_functions"].append(source["id"])
    data["elapsed_seconds"] = round(time.monotonic() - started, 6)
    return {"status": "inspected", "inspection": artifact(workspace, output, data)}


def found_ids(node, key="id"):
    if isinstance(node, dict):
        yield from (value for name, value in node.items() if name == key and isinstance(value, str))
        for value in node.values():
            yield from found_ids(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from found_ids(value, key)


def resource_ids(observation, category):
    if category == "templates":
        return {item["id"] for item in observation[category]["candidates"]}
    if category == "mappings":
        return {item["id"] for outcome in observation[category]
                for group in ("records", "related_parents") for item in outcome[group]}
    ids = {item["id"] for outcome in observation["blocks"] for item in outcome["templates"] if item["kind"] == "block"}
    if observation["match"]:
        ids.update(found_ids(observation["match"], "template_id"))
    return ids


def catalog_identity():
    paths = list((SKILL / "assets/plan9-arm64").rglob("*.tmpl"))
    paths.extend(SKILL / name for name in (
        "assets/plan9-arm64/index.json",
        "assets/plan9-arm64/blocks/index.json",
        "source-migration-scan/references/go-plan9-amd64-arm64-mapping.csv",
        "source-migration-scan/references/go-plan9-amd64-mnemonics.json",
        "source-migration-scan/scripts/query_plan9_mapping.py",
        "scripts/plan9_resources.py", "scripts/plan9_templates.py", "scripts/plan9_blocks.py",
        "scripts/plan9_block_facts.py", "scripts/plan9_region_scope.py",
        "scripts/plan9_region_discovery.py", "scripts/plan9_region_match.py",
    ))
    return {path.relative_to(SKILL).as_posix(): sha256_file(path) for path in sorted(paths)}


def inspect_mappings(observation, catalog, corpus, index, features, version):
    from plan9_templates import go_version
    from query_plan9_mapping import lookup_result, query_mnemonic

    if observation["goarch"] != "amd64":
        return [], []
    instructions = observation["instructions"]
    parents = {row["id"]: row["parent_id"] for row in corpus}
    forms = {}
    positions = {}
    for line, text in instructions.items():
        if text not in forms:
            try:
                direct = index.get(query_mnemonic(text), set())
            except ValueError:
                direct = set()
            related = set(direct)
            for identifier in direct:
                parent = parents[identifier]
                while parent:
                    related.add(parent)
                    parent = parents[parent]
            forms[text] = {"source_form": text, "record_ids": sorted(direct), "parent_ids": sorted(related - direct)}
        positions[int(line)] = forms[text]["record_ids"]
    found = {identifier for form in forms.values() for identifier in form["record_ids"]}
    lookup = lookup_result(corpus, [row for row in corpus if row["id"] in found], len(found))
    lookup["forms"] = list(forms.values())
    available = [entry for entry in catalog["templates"] if entry["kind"] == "rule"
                 and set(entry["features"]) <= set(features) and go_version(version) >= go_version(entry["min_go"])]
    lines = sorted(positions)
    rules = []
    for entry in available:
        rule = entry["id"]
        rule_corpus = set(entry["corpus_ids"]).intersection(RULE_FORMS.get(rule, ()))
        for index, line in enumerate(lines):
            for identifier in sorted(rule_corpus.intersection(positions[line])):
                source_lines = lines[index:index + 2] if rule == "branch-signed-greater" else [line]
                if source_form(rule, identifier, source_lines, instructions):
                    rules.append({"id": rule, "corpus_id": identifier, "source_lines": source_lines,
                                  "source_forms": source_forms(source_lines, observation)})
    return [lookup], rules


def mapping_positions(observation):
    forms = {entry["source_form"]: set(entry["record_ids"] + entry["parent_ids"])
             for lookup in observation["mappings"] for entry in lookup["forms"]}
    return {int(line): forms.get(text, set()) for line, text in observation["instructions"].items()}


def verify_dispositions(observation, function):
    resources = function["resources"]
    if set(resources) != set(CLASSES):
        raise WorkspaceError("Record all three resource classes")
    lines = {int(line) for line in observation["instructions"]}
    regions = {region["region_id"]: region for region in (observation["match"] or {}).get("regions", [])}
    rules_by_line = mapping_positions(observation)
    executable = {(item["corpus_id"], item["id"], tuple(item["source_lines"])) for item in observation["executable_rules"]}
    covered = set()
    alternatives = set()
    for category in CLASSES:
        matches = resource_ids(observation, category)
        entries = resources[category]
        if not isinstance(entries, list) or not entries:
            raise WorkspaceError(f"{category}: missing disposition")
        for entry in entries:
            status = entry.get("status")
            if status not in STATUSES:
                raise WorkspaceError(f"{category}: invalid disposition")
            require_reason(entry)
            selected = entry.get("id")
            if status in {"use", "reference"} and selected not in matches:
                raise WorkspaceError(f"{category}: resource has no matching inspection evidence: {selected}")
            if category == "templates" and status in {"use", "reference"}:
                template = next(item for item in observation["templates"]["candidates"] if item["id"] == selected)
                entry["kind"] = template["kind"]
            positions = entry.get("source_lines", [])
            if (not isinstance(positions, list) or any(type(n) is not int or n not in lines for n in positions)
                    or len(set(positions)) != len(positions)):
                raise WorkspaceError("Resource positions must refer to distinct inspected source instructions")
            positions = sorted(positions)
            if status == "miss" and not observation[category] and not (category == "blocks" and observation["match"]):
                raise WorkspaceError(f"{category}: a miss requires a search result")
            if category == "mappings" and status == "reference":
                if not positions or any(selected not in rules_by_line[line] for line in positions):
                    raise WorkspaceError("Locate each instruction form informed by the corpus reference")
                if entry.get("alternative"):
                    require_reason({"reason": entry["alternative"]})
                    alternatives.update((selected, line) for line in positions)
            if status == "use":
                if category != "templates" and not positions:
                    raise WorkspaceError("An adopted block or mapping needs source locations")
                if category == "mappings":
                    if (selected, entry.get("block_id"), tuple(positions)) not in executable:
                        raise WorkspaceError("Executable rule does not match the architecture, operands or required features")
                if category == "templates":
                    if entry["kind"] != "kernel":
                        raise WorkspaceError("Structure examples are references for the surrounding implementation")
                if category == "blocks":
                    if entry.get("region_id"):
                        region = regions.get(entry["region_id"])
                        if not region or not any(
                            variant["template_id"] == selected and variant["status"] == "candidate"
                            for family in region["families"] for variant in family["variants"]
                        ):
                            raise WorkspaceError("Selected block is not a ready match for the source region")
                        region_lines = {instruction["line"] for block in observation["scope"]["functions"][0]["blocks"]
                                        if block["id"] in region["blocks"] for instruction in block["instructions"]}
                        if not set(positions) <= region_lines:
                            raise WorkspaceError("Code block locations must belong to the reviewed source region")
                    elif not any(selected == row["id"] for outcome in observation["blocks"] for row in outcome["templates"]):
                        raise WorkspaceError("Select the matched region or record a source-based block search")
                claimed = lines if category == "templates" else set(positions)
                if claimed & covered:
                    raise WorkspaceError("Executable resource applications overlap at the same source instruction")
                covered.update(claimed)
            if positions:
                entry["source_lines"] = positions
                entry["source_forms"] = source_forms(positions, observation)
    for item in function.get("retained", []):
        require_reason(item)
        positions = item["source_lines"]
        if (not isinstance(positions, list) or not positions
                or any(type(line) is not int or line not in lines for line in positions)
                or set(positions) & covered):
            raise WorkspaceError("Retained code must identify distinct inspected instructions")
        covered.update(positions)
    gaps = function["model_gaps"]
    if not isinstance(gaps, list):
        raise WorkspaceError("model_gaps must be an array")
    for gap in gaps:
        require_reason(gap)
        positions = gap["source_lines"]
        if (not isinstance(positions, list) or any(type(n) is not int or n not in lines for n in positions)
                or (not positions and not gap.get("integration"))):
            raise WorkspaceError("A model gap needs source locations or an explicit integration task")
        if set(positions) & covered:
            raise WorkspaceError("A model gap cannot replace already planned executable resources")
        for corpus_id, rule, (line, *_) in executable:
            if rule in DIRECT_RULES and line in positions and (corpus_id, line) not in alternatives:
                raise WorkspaceError(f"Source line {line} has an executable mapping; use it or record the alternative")
        covered.update(positions)
    if lines - covered:
        raise WorkspaceError(f"{observation['symbol']}: source instructions still lack a resource or gap: "
                             + ", ".join(map(str, sorted(lines - covered)[:20])))


def planned_uses(plan):
    return {(function["id"], category, item["id"], tuple(sorted(item.get("source_lines", []))))
            for function in plan["functions"] for category in CLASSES
            for item in function["resources"][category] if item["status"] == "use"}


def freeze_plan(workspace, spec_path):
    from plan9_tasks import require_active_plan

    spec = read_json(workspace.path(spec_path))
    inspection = read_json(verify_ref(workspace, spec["inspection"]))
    if inspection["catalog"] != catalog_identity():
        raise WorkspaceError("Resource catalog changed after inspection")
    require_active_plan(workspace, inspection["task_plan"])
    task_plan, task, _ = task_context(workspace, inspection["task_plan"], inspection["task_id"])
    if task_plan["base_commit"] != inspection["base_commit"]:
        raise WorkspaceError("Inspection is for a different migration")
    identifier(spec["candidate_id"])
    revision = spec["revision"]
    if type(revision) is not int or revision < 1:
        raise WorkspaceError("Expected a positive candidate revision")
    functions = spec["functions"]
    observed = {item["id"]: item for item in inspection["functions"]}
    if len(functions) != len(observed) or {item["id"] for item in functions} != set(observed):
        raise WorkspaceError("Plan and inspection cover different functions")
    for function in functions:
        item = observed[function["id"]]
        if item["facts"]:
            verify_ref(workspace, item["facts"])
        if item["semantics"]:
            verify_ref(workspace, item["semantics"])
        verify_dispositions(item, function)
        for field in ("file", "symbol", "source_sha256", "goarch"):
            function[field] = item[field]
    tests = spec["differential_tests"]
    if not isinstance(tests, list) or not tests or any(not re.fullmatch(r"Test\w*(?:/[^\s/]+)*", x) for x in tests):
        raise WorkspaceError("Freeze the shared, named differential tests before generation")
    inputs = spec["inputs"]
    if not isinstance(inputs, list) or not inputs:
        raise WorkspaceError("Freeze the differential inputs before generation")
    for item in inputs:
        verify_ref(workspace, item)
    generation = spec["generation"]
    mode = generation.get("mode")
    if mode not in {"instantiate", "compose", "candidate", "patch"}:
        raise WorkspaceError("Unknown resource generation route")
    data = {"schema_version": 1, "status": "planned", "workspace": str(workspace.root),
            "repo": workspace.relative(workspace.repo), "inspection": spec["inspection"],
            "task_plan": inspection["task_plan"], "task_id": task["id"], "base_commit": inspection["base_commit"],
            "parent_tree": inspection["parent_tree"], "candidate_id": spec["candidate_id"], "revision": revision,
            "functions": functions, "generation": generation, "go_version": inspection["go_version"],
            "go": task_plan["build_context"]["go"], "toolchain": inspection["toolchain"], "cfg": task_plan.get("cfg"),
            "features": inspection["features"],
            "differential_tests": tests, "inputs": inputs, "write_paths": task["write_paths"]}
    uses = planned_uses(data)
    template_ids = {entry[2] for entry in uses if entry[1] == "templates"}
    block_ids = [entry[2] for entry in uses if entry[1] == "blocks"]
    block_ids.extend(item["block_id"] for function in functions for item in function["resources"]["mappings"]
                     if item["status"] == "use")
    if mode == "instantiate":
        if template_ids != {generation["template_id"]} or block_ids or len(functions) != 1:
            raise WorkspaceError("Instantiation must match the selected whole function template")
    elif mode in {"compose", "candidate"}:
        if template_ids or not block_ids or Counter(generation["blocks"]) != Counter(block_ids):
            raise WorkspaceError("Composition must contain the selected blocks and executable rules")
    elif uses:
        raise WorkspaceError("A hand-written route cannot replace selected executable resources")
    if mode != "patch" and not all(generation.get(key) for key in ("package", "function")):
        raise WorkspaceError("Freeze the target package and function for generation")
    if mode == "candidate":
        matching = [(function["id"], entry) for function in functions for entry in function["resources"]["blocks"]
                    if entry["status"] == "use" and entry.get("region_id") == generation.get("region")]
        if not generation.get("region") or len(matching) != 1 or generation.get("source_function") != matching[0][0]:
            raise WorkspaceError("Bind the helper to its single reviewed source function and region")
    destination = f"asm_graph/resource-plans/{spec['candidate_id']}/{revision}.json"
    return {"status": "planned", "resource_plan": artifact(workspace, destination, data)}


def load_plan(workspace, path, *, current_catalog=False):
    plan = read_json(path)
    if (plan.get("schema_version") != 1 or plan.get("status") != "planned"
            or Path(plan["workspace"]).resolve() != workspace.root
            or path != workspace.path(f"asm_graph/resource-plans/{identifier(plan['candidate_id'])}/{plan['revision']}.json")):
        raise WorkspaceError("Use the sealed resource plan for this migration")
    inspection = read_json(verify_ref(workspace, plan["inspection"]))
    if current_catalog and inspection["catalog"] != catalog_identity():
        raise WorkspaceError("Resource catalog changed after inspection")
    for item in inspection["functions"]:
        for key in ("facts", "semantics"):
            if item[key]:
                verify_ref(workspace, item[key])
    for item in plan["inputs"]:
        verify_ref(workspace, item)
    task_plan, task, _ = task_context(workspace, plan["task_plan"], plan["task_id"])
    if (task_plan["base_commit"] != plan["base_commit"]
            or [*task["write_paths"]] != plan["write_paths"]
            or not {entry["id"] for entry in plan["functions"]} <= set(task["functions"])):
        raise WorkspaceError("Resource plan is no longer within the scheduled task")
    for item in plan["functions"]:
        data = workspace.git_bytes("cat-file", "blob", f"{plan['parent_tree']}:{item['file']}")
        if digest(data) != item["source_sha256"]:
            raise WorkspaceError("Resource plan source identity changed")
    return plan


def check_generation(path, mode, args, requested):
    from plan9_tasks import require_active_plan

    path = Path(path).resolve()
    plan = read_json(path)
    workspace = Workspace(plan["workspace"], plan["repo"])
    plan = load_plan(workspace, workspace.path(path), current_catalog=True)
    require_active_plan(workspace, plan["task_plan"])
    generation = plan["generation"]
    modes = {generation["mode"]}
    if generation["mode"] == "candidate":
        modes.add("compose")
    if mode not in modes or any(generation.get(key) != value for key, value in requested.items()):
        raise WorkspaceError("Generation arguments differ from the approved resource plan")
    if mode == "candidate":
        if (generation["source_function"] != args.source_function or not plan["cfg"]
                or verify_ref(workspace, plan["cfg"]) != Path(args.cfg).resolve()):
            raise WorkspaceError("Candidate source and CFG differ from the approved resource plan")
        inspection = read_json(verify_ref(workspace, plan["inspection"]))
        approved = {verify_ref(workspace, item["semantics"]) for item in inspection["functions"] if item["semantics"]}
        if not args.regions or not {Path(item).resolve() for item in args.regions} <= approved:
            raise WorkspaceError("Candidate semantic inputs were not inspected")
    if generation["function"] != args.function or generation["package"] != args.package:
        raise WorkspaceError("Generation target differs from the approved resource plan")
    if str(args.go_version).removeprefix("go") != str(plan["go_version"]).removeprefix("go"):
        raise WorkspaceError("Generation Go version differs from the approved resource plan")
    features = (getattr(args, "feature", None) or [])
    if not set(features) <= set(plan["features"]):
        raise WorkspaceError("Generation requested target features absent from the inspection")
    if not args.go or Path(args.go).resolve() != Path(plan["go"]).resolve():
        raise WorkspaceError("Generation must use the migration's locked Go executable")
    toolchain = plan["toolchain"]
    if (sha256_file(toolchain["path"]) != toolchain["binary_sha256"]
            or sha256_file(toolchain["assembler_path"]) != toolchain["assembler_sha256"]):
        raise WorkspaceError("The locked Go binary or its assembler changed after resource inspection")
    destination = workspace.path(args.output)
    if (workspace.repo == destination or workspace.repo in destination.parents
            or any((parent / ".git").exists()
                   for parent in (destination, *destination.parents) if workspace.root in parent.parents)):
        raise WorkspaceError("Generate into the isolated work directory")
    return {"sha256": sha256_file(path)}


def verified_target(workspace, result, changes, target, *, model=False):
    if target["file"] not in changes:
        raise WorkspaceError("Locate the target in a changed file")
    blob = workspace.git_bytes("cat-file", "blob", f"{result}:{target['file']}")
    text = blob.decode("utf-8")
    assembly = target["file"].endswith(".s")
    data = model and assembly and target.get("kind") == "data"
    start, lines = symbol_text(text, target["symbol"]) if assembly and not data else (1, text.splitlines())
    first, last = target["first_line"], target["last_line"]
    if type(first) is not int or type(last) is not int or not start <= first <= last < start + len(lines):
        raise WorkspaceError("Target range must be inside the changed file or assembly symbol")
    snippet = "\n".join(lines[first - start:last - start + 1])
    if data:
        symbol = target["symbol"].removesuffix("(SB)").lstrip("·")
        directive = re.compile(r"(?:DATA|GLOBL)\s+·?" + re.escape(symbol) + r"(?:\+(?:0[xX][0-9a-fA-F]+|\d+))?\(SB\)")
        code = [line.split("//", 1)[0].strip() for line in snippet.splitlines()]
        active = [line for line in code if line]
        if not active or any(not directive.match(line) for line in active):
            raise WorkspaceError("A data target must locate the specified DATA or GLOBL symbol")
    if digest(snippet.encode()) != target.get("sha256"):
        raise WorkspaceError("Target range digest differs from its result tree")
    return blob, snippet


def verify_used_resources(workspace, plan, plan_ref, use, result, manifest, *, verify_current_rules=True):
    from plan9_blocks import DEFAULT_BLOCKS, assembly_fragment, expand_block

    if use.get("plan_sha256") != plan_ref["sha256"] or use.get("result_tree") != result:
        raise WorkspaceError("Actual resource use must identify this plan and candidate result tree")
    changes = set(workspace.git("diff", "--name-only", "--no-renames", plan["parent_tree"], result, "--").splitlines())
    if not changes <= set(plan["write_paths"]):
        raise WorkspaceError("Candidate writes outside the scheduled task: " + ", ".join(sorted(changes - set(plan["write_paths"]))))
    generation = plan["generation"]
    if generation["mode"] != "patch":
        if not manifest or (manifest.get("resource_plan") or {}).get("sha256") != plan_ref["sha256"]:
            raise WorkspaceError("Generator manifest was not produced under this plan")
        if generation["mode"] == "instantiate":
            if manifest.get("template_id") != generation["template_id"]:
                raise WorkspaceError("Generation manifest used a different template")
        elif [entry["template_id"] for entry in manifest.get("blocks", [])] != generation["blocks"]:
            raise WorkspaceError("Generation manifest used different composition blocks")
    functions = {item["id"]: item for item in plan["functions"]}
    inspection = read_json(verify_ref(workspace, plan["inspection"]))
    sources = {item["id"]: item for item in inspection["functions"]}
    expected = planned_uses(plan)
    observed = set()
    instances = set()
    catalog = None
    for entry in use["uses"]:
        key = (entry["function_id"], entry["category"], entry["id"], tuple(sorted(entry.get("source_lines", []))))
        if key not in expected or key in observed:
            raise WorkspaceError("Actual resource use disagrees with planned resource locations")
        target = entry["target"]
        if not target["file"].endswith(".s"):
            raise WorkspaceError("Locate the actual resource in changed assembly")
        blob, snippet = verified_target(workspace, result, changes, target)
        managed = "context" in sources[key[0]]
        if managed and key[1] in {"blocks", "mappings"}:
            planned = next(item for item in functions[key[0]]["resources"][key[1]]
                           if item["id"] == key[2] and item.get("source_lines") == list(key[3]) and item["status"] == "use")
            rule = planned["block_id"] if key[1] == "mappings" else key[2]
            canonical = assembly_fragment(snippet)
            for source in planned["source_forms"] if key[1] == "mappings" else []:
                expected_opcode = RULE_OPCODES.get((key[2], source["text"].split()[0]))
                if expected_opcode and not any(line.split()[0] == expected_opcode for line in canonical.splitlines()):
                    raise WorkspaceError(f"{key[2]} at source line {source['line']} must generate {expected_opcode}")
            choices = [record for record in manifest["blocks"] if record["template_id"] == rule
                       and record.get("emitted", {}).get("sha256") == digest(canonical.encode())
                       and (not entry.get("instance_id") or entry["instance_id"] == record["id"])]
            if len(choices) != 1 or choices[0]["id"] in instances:
                raise WorkspaceError(f"{key[2]} must identify a distinct generated slot preserved at the target location")
            instances.add(choices[0]["id"])
            if key[1] == "mappings" and verify_current_rules:
                if catalog is None:
                    catalog = {item["id"]: item for item in read_json(DEFAULT_BLOCKS / "index.json")["templates"]}
                original, _ = expand_block(DEFAULT_BLOCKS, catalog[rule], choices[0])
                verify_rule_immediates(rule, planned["source_forms"], choices[0]["bindings"])
                if assembly_fragment(original) != canonical:
                    raise WorkspaceError(f"{key[2]} does not have the expected operands and instructions for {rule}")
        elif key[1] == "mappings":
            # Pre-upgrade archives have no generated slot attestations.
            instructions = sources[key[0]]["instructions"]
            for line in key[3]:
                opcode = instructions[str(line)].split()[0]
                expected_opcode = RULE_OPCODES.get((key[2], opcode))
                code = [s.split("//", 1)[0].strip() for s in snippet.splitlines()]
                if expected_opcode:
                    instructions_present = [s.split()[0] for s in code if INSTRUCTION.match(s)]
                    if expected_opcode not in instructions_present or (
                            key[2] == "V45" and "CRC32W" in instructions_present):
                        raise WorkspaceError(f"{key[2]} at source line {line} must generate {expected_opcode}")
        if manifest:
            generated = set(manifest["outputs"].values())
            if digest(blob) not in generated and digest(blob.replace(b"\r\n", b"\n")) not in generated:
                require_reason(entry.get("integration", {}))
                original = verify_ref(workspace, entry["integration"]["generated"])
                if sha256_file(original) not in generated:
                    raise WorkspaceError("Integrated edits must reference the original generated assembly")
                if not entry["integration"].get("difference"):
                    raise WorkspaceError("Describe the actual change made while integrating the generated assembly")
        observed.add(key)
    if observed != expected:
        raise WorkspaceError("The result tree is missing planned resources")
    actual_model = use["model_gaps"]
    if not isinstance(actual_model, list):
        raise WorkspaceError("Record actual model work for all planned gaps")
    gap_keys = set()
    for item in actual_model:
        require_reason(item)
        key = (item["function_id"], item["index"])
        function = functions[key[0]]
        if type(key[1]) is not int or not 0 <= key[1] < len(function["model_gaps"]) or key in gap_keys:
            raise WorkspaceError("Actual model work must reference a distinct planned gap")
        if not item.get("target") and not item.get("disposition"):
            raise WorkspaceError("Locate model-written code or record why the gap was not used")
        if item.get("target"):
            if "context" in sources[key[0]]:
                verified_target(workspace, result, changes, item["target"], model=True)
            elif item["target"]["file"] not in changes:
                raise WorkspaceError("Model-written code must refer to a changed file")
        references = item.get("mapping_references", [])
        gap = function["model_gaps"][key[1]]
        applicable = {row["id"] for row in function["resources"]["mappings"]
                      if row["status"] == "reference" and set(row.get("source_lines", [])) & set(gap["source_lines"])}
        if (not isinstance(references, list) or any(value not in applicable for value in references)
                or (references and not item.get("target"))):
            raise WorkspaceError("Model mapping references must identify earlier corpus guidance for that source range")
        gap_keys.add(key)
    if gap_keys != {(item["id"], i) for item in plan["functions"] for i in range(len(item["model_gaps"]))}:
        raise WorkspaceError("Some model gaps have no actual disposition")


def check_record(workspace, spec, *, required=False):
    from plan9_tasks import active_plan

    if "resource_plan" not in spec:
        if required or active_plan(workspace)[0] is not None:
            raise WorkspaceError("A managed migration must archive its sealed resource plan")
        return None
    plan_ref = spec["resource_plan"]
    plan = load_plan(workspace, verify_ref(workspace, plan_ref))
    for key in ("candidate_id", "revision", "parent_tree", "base_commit"):
        if spec[key] != plan[key]:
            raise WorkspaceError(f"Candidate archive disagrees with the resource plan: {key}")
    if not any(item["file"] == spec["source_file"] and item["symbol"] == spec["symbol"]
               for item in plan["functions"]):
        raise WorkspaceError("The candidate source function was not inspected")
    mode = plan["generation"]["mode"]
    if spec["mode"] != ("compose" if mode == "candidate" else mode):
        raise WorkspaceError("Candidate archive uses a different generation route")
    if spec.get("failure_log") or spec.get("status") == "not_generated":
        return {"plan": plan_ref}
    if not set(plan["differential_tests"]) <= set(spec.get("differential_tests", [])):
        raise WorkspaceError("Candidate archive omits the differential tests frozen before generation")
    archived_inputs = set()
    for item in spec.get("inputs", []):
        path = workspace.path(item["path"] if isinstance(item, dict) else item)
        archived_inputs.add((workspace.relative(path), sha256_file(path)))
    if not {(item["path"], item["sha256"]) for item in plan["inputs"]} <= archived_inputs:
        raise WorkspaceError("Candidate archive omits the pre-generation differential inputs")
    if Path(spec["go"]).resolve() != Path(plan["go"]).resolve():
        raise WorkspaceError("Candidate archive must use the same locked Go as the resource plan")
    use_ref = spec["resource_use"]
    use = read_json(verify_ref(workspace, use_ref))
    manifest = read_json(workspace.path(spec["generator"]["manifest"])) if mode != "patch" else None
    verify_used_resources(workspace, plan, plan_ref, use, workspace.tree(spec["result_tree"]), manifest)
    return {"plan": plan_ref, "use": use_ref}


def verify_archive(workspace, archive, *, current=False):
    evidence = archive.get("resources")
    if not evidence:
        raise WorkspaceError("Selected candidate has no checked resource plan and actual application record")
    plan_ref = evidence["plan"]
    plan = load_plan(workspace, verify_ref(workspace, plan_ref), current_catalog=current)
    use = read_json(verify_ref(workspace, evidence["use"]))
    if any(archive[key] != plan[key] for key in ("candidate_id", "revision", "parent_tree", "base_commit")):
        raise WorkspaceError("Archived resource plan belongs to a different candidate revision")
    manifest = read_json(verify_ref(workspace, archive["generator"]["manifest"])) if "generator" in archive else None
    verify_used_resources(workspace, plan, plan_ref, use, archive["result_tree"], manifest, verify_current_rules=current)
    return plan


def delivery_resources(workspace, selection, archives, *, required=False, active=None):
    """Reconcile planned and actually integrated resources for the release tree."""
    from plan9_tasks import active_plan, plan_lineage, task_contract

    key = lambda item: (item["candidate_id"], item["revision"])
    task_plan_ref, task_plan = active if active is not None else active_plan(workspace, required=required)
    if task_plan is None:
        if required or any("resources" in entry for entry in archives.values()):
            raise WorkspaceError("A managed delivery requires its phase 4 task plan")
        return None
    if task_plan["base_commit"] != selection["base_commit"]:
        raise WorkspaceError("Delivery and phase 4 task plan use different baselines")
    lineage = plan_lineage(workspace, task_plan_ref, task_plan)
    archived_plans = {}
    for entry in workspace.path("asm_graph/resource-plans").glob("*/*.json"):
        value = load_plan(workspace, workspace.path(entry))
        if value["task_plan"] not in lineage:
            raise WorkspaceError("Candidate resource plan is outside the active task plan lineage")
        archived_plans[key(value)] = (entry, value)
    excluded = {key(item): item for item in selection["excluded"]}
    omitted = set(archived_plans) - set(archives) - set(excluded)
    if omitted:
        raise WorkspaceError(f"List all unselected resource-plan revisions in excluded: {sorted(omitted)}")
    unplanned = (set(archives) | set(excluded)) - set(archived_plans)
    if unplanned:
        raise WorkspaceError(f"Managed candidate revisions have no sealed resource plan: {sorted(unplanned)}")
    dispositions = {}
    for item in selection.get("function_dispositions", []):
        require_reason(item)
        function_id = item["function_id"]
        if function_id in dispositions or item["status"] not in {"retained", "not-generated", "unverified"}:
            raise WorkspaceError("Invalid function disposition in delivery selection")
        dispositions[function_id] = item
    applied = set()
    rows = []
    for pair, archive in archives.items():
        plan = verify_archive(workspace, archive, current=True)
        entry, _ = archived_plans[pair]
        if archive["resources"]["plan"] != ref(workspace, entry):
            raise WorkspaceError("Selected candidate is missing from the frozen migration plans")
        if plan["task_plan"] != task_plan_ref:
            old = read_json(verify_ref(workspace, plan["task_plan"]))
            task_id = plan["task_id"]
            if task_contract(workspace, old, task_id) != task_contract(workspace, task_plan, task_id):
                raise WorkspaceError(f"Active plan changes the contract of selected candidate {pair}")
        applied.update(item["id"] for item in plan["functions"])
    for pair, (entry, plan) in sorted(archived_plans.items()):
        archive = archives.get(pair)
        historic = workspace.path(f"reports/plan9-candidates/{pair[0]}/{pair[1]}/replay.json")
        prior = archive or (read_json(historic) if historic.is_file() else None)
        actual = None
        if prior and ((prior.get("resources") or {}).get("plan") != ref(workspace, entry)
                      or any(prior[field] != plan[field] for field in ("candidate_id", "revision", "base_commit",
                                                                      "parent_tree"))):
            raise WorkspaceError(f"Archived candidate receipt does not correspond to resource plan {pair}")
        if prior and (prior.get("resources") or {}).get("use"):
            if not archive:
                verify_archive(workspace, prior)
            actual = read_json(verify_ref(workspace, prior["resources"]["use"]))
        disposition = excluded.get(pair)
        candidate_status = "selected" if archive else disposition["status"]
        for function in plan["functions"]:
            use = [item for item in actual["uses"] if item["function_id"] == function["id"]] if actual else []
            model = [item for item in actual["model_gaps"] if item["function_id"] == function["id"]] if actual else []
            rows.append({"function_id": function["id"], "symbol": function["symbol"],
                         "candidate_id": pair[0], "revision": pair[1], "plan": ref(workspace, entry),
                         "task_plan": plan["task_plan"], "status": candidate_status,
                         "reason": None if archive else disposition["reason"],
                         "evidence": None if archive else disposition.get("evidence"),
                         "withdrawal": None if archive else disposition.get("withdrawal"),
                         "failure": prior.get("failure_log") if prior else None,
                         "resources": function["resources"], "planned_gaps": function["model_gaps"],
                         "retained": function.get("retained", []),
                         "actual_use": use, "model_work": model})
    scope = {function for task in task_plan["tasks"] for function in task["functions"]}
    if (applied & dispositions.keys() or not dispositions.keys() <= scope
            or scope - applied - dispositions.keys()):
        raise WorkspaceError("Account for all scheduled source functions in the selected candidates or function dispositions")
    incomplete = (any(item["status"] != "retained" for item in dispositions.values())
                  or any(item["status"] == "unverified" for item in excluded.values()))
    return {"task_plan": task_plan_ref, "candidates": rows, "function_dispositions": list(dispositions.values()),
            "completion": "partial" if incomplete else "complete"}


def render_summary(report):
    """Render the resource section verbatim from checked delivery evidence."""
    lines = ["## 八、逐函数资源使用与候选历史", ""]
    if report.get("completion") == "partial":
        lines.extend(["本轮迁移仍有验证或交付缺口。以下记录包含已核验交付的部分。", ""])
    categories = {"templates": "整函数模板", "blocks": "代码块模板", "mappings": "指令映射"}
    for item in report["candidates"]:
        lines.append(f"### {item['symbol']} · {item['candidate_id']} / {item['revision']}")
        lines.append("")
        lines.append(f"- 状态 `{item['status']}`" + (f" · {item['reason']}" if item["reason"] else ""))
        if item["failure"]:
            lines.append(f"- 生成失败证据 · `{item['failure']['path']}`")
        if item.get("evidence"):
            lines.append(f"- 处置证据 · `{item['evidence']['path']}`")
        if item.get("withdrawal"):
            lines.append(f"- 已撤回的交付提案 · `{item['withdrawal']['proposal']['path']}`")
        for source in item["retained"]:
            lines.append(f"- 保留原逻辑 · {source['reason']}")
        for category in CLASSES:
            for resource in item["resources"][category]:
                label = f" `{resource['id']}`" if "id" in resource else ""
                if category == "mappings" and resource.get("block_id"):
                    label += f" / `{resource['block_id']}`"
                source = ", ".join(f"第 {form['line']} 行 `{form['text']}`" for form in resource.get("source_forms", []))
                evidence = f" · {source}" if source else ""
                title = "结构示例" if resource.get("kind") == "structure" else categories[category]
                lines.append(f"- {title}{label} · {resource['status']}{evidence} · {resource['reason']}")
        for record in item["actual_use"]:
            target = record["target"]
            key = (record["id"], record.get("source_lines", []))
            rule = next((entry.get("block_id") for entry in item["resources"][record["category"]]
                         if (entry.get("id"), entry.get("source_lines", [])) == key and entry["status"] == "use"), None)
            named = f"`{record['id']}`" + (f" / `{rule}`" if rule else "")
            lines.append(f"- 实际应用 {named} · `{target['file']}` "
                         f"{target['symbol']} 第 {target['first_line']}–{target['last_line']} 行")
        for record in item["model_work"]:
            planned = item["planned_gaps"][record["index"]]
            source = ", ".join(map(str, planned["source_lines"])) or planned.get("integration", "")
            target = record.get("target")
            destination = target["file"] if target else record.get("disposition", "")
            if target and "first_line" in target:
                if target.get("symbol"):
                    destination += " " + target["symbol"]
                destination += f" 第 {target['first_line']}–{target['last_line']} 行"
            references = ", ".join(f"`{value}`" for value in record.get("mapping_references", []))
            guidance = f" · 参考语料 {references}" if references else ""
            lines.append(f"- 模型补写 · {source} · {destination}{guidance} · {record['reason']}")
        lines.append("")
    for item in report["function_dispositions"]:
        lines.append(f"- `{item['function_id']}` · {item['status']} · {item['reason']}")
    return "\n".join(lines) + "\n"
