"""Resource inspection, generation authorization and integration evidence for Plan 9."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

SKILL = Path(__file__).resolve().parents[1]
CLASSES = ("templates", "blocks", "mappings")
STATUSES = {"use", "reference", "miss", "inapplicable", "gap"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
TEXT = re.compile(r"^[ \t]*TEXT\s+([^\s,]+)\s*\(SB\)", re.M)
INSTRUCTION = re.compile(r"^[A-Z][A-Z0-9]*\b")
# These exact, hardware-native forms can be audited in the integrated source.
RULE_OPCODES = {("V45", "CRC32L"): "CRC32CW", ("S57", "SHRXQ"): "LSR"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise WorkspaceError("Invalid plan/task/candidate identifier")
    return value


def require_reason(item):
    if not isinstance(item.get("reason"), str) or not item["reason"].strip():
        raise WorkspaceError("An evidence-backed disposition requires a reason")


def run_json(script, arguments):
    process = subprocess.run([sys.executable, "-B", str(SKILL / script), *map(str, arguments)],
                             capture_output=True, text=True, check=False)
    if process.returncode:
        raise WorkspaceError(f"{script}: {process.stderr.strip() or process.stdout.strip()}")
    value = json.loads(process.stdout)
    if value.get("truncated"):
        raise WorkspaceError(f"{script}: resource results are truncated")
    return value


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


def collect_function(workspace, spec, task_plan, source, request):
    source_file = source["file"]
    parent = workspace.tree(spec["parent_tree"])
    original = workspace.git_bytes("cat-file", "blob", f"{parent}:{source_file}")
    checked_out = workspace.path(workspace.repo / source_file)
    checked_out.relative_to(workspace.repo)
    live = checked_out.read_bytes()
    if live.replace(b"\r\n", b"\n") != original.replace(b"\r\n", b"\n"):
        raise WorkspaceError(f"Inspect the frozen candidate tree, not changed source: {source_file}")
    query = request["query"]
    if not isinstance(query, str) or not query.strip():
        raise WorkspaceError("Expected a function contract query")
    features = spec.get("features", [])
    go_version = spec["go_version"]
    options = ["--go-version", go_version]
    template_search = run_json("scripts/plan9_templates.py", [
        "search", query, "--phase", 4, *options, "--abi", request.get("abi", "ABI0"),
        *(token for feature in features for token in ("--feature", feature)),
        *(["--signature", request["signature"]] if request.get("signature") else []),
    ])
    selectors = request.get("region_queries", [])
    if not isinstance(selectors, list) or any(not isinstance(x, str) or not x.strip() for x in selectors):
        raise WorkspaceError("region_queries must contain nonempty contract terms")
    block_results = [run_json("scripts/plan9_blocks.py", [
        "search", term, "--limit", 10000, *options,
        *(token for feature in features for token in ("--feature", feature)),
    ]) for term in selectors]
    scope = None
    facts = None
    match = None
    discovery = None
    semantics = request.get("semantics")
    if semantics:
        verify_ref(workspace, semantics)
    cfg_ref = task_plan.get("cfg")
    if not cfg_ref:
        handoff = read_json(verify_ref(workspace, task_plan["handoff"]))
        cfg_ref = handoff.get("cfg")
    cfg = verify_ref(workspace, cfg_ref) if cfg_ref else None
    instructions = source_instructions(live.decode("utf-8"), source["symbol"])
    if cfg:
        graph = read_json(cfg)
        function = next((entry for entry in graph["functions"] if entry["id"] == source["id"]), None)
        if function and graph["source_sha256"].get(source_file) == digest(live):
            common = ["--cfg", cfg, "--function", source["id"]]
            scope = run_json("scripts/plan9_blocks.py", ["scope", *common])
            discovery = run_json("scripts/plan9_blocks.py", ["discover", *common])
            reached = set(scope["functions"][0]["reachable_blocks"])
            instructions = {entry["line"]: entry["text"] for block in function["blocks"]
                            if block["id"] in reached for entry in block["instructions"]}
            facts_result = run_json("scripts/plan9_block_facts.py", [
                *common, "--project-root", workspace.repo, "--work-dir", workspace.root,
            ])
            facts = ref(workspace, facts_result["facts"])
            if semantics:
                match = run_json("scripts/plan9_blocks.py", [
                    "match", *common, "--regions", verify_ref(workspace, semantics),
                    *options, "--features", *features,
                ])
    if scope is None:
        require_reason({"reason": request.get("cfg_gap")})
        if not selectors:
            raise WorkspaceError("A CFG fallback requires source-based region queries")
    elif match is None and not selectors:
        raise WorkspaceError("Provide reviewed regions or explicit source-based block queries")

    # Search identical forms only once, retaining each source instruction for the plan.
    forms = list(dict.fromkeys(instructions.values()))
    mapping_results = [
        run_json("source-migration-scan/scripts/query_plan9_mapping.py", [
            "--limit", 10000, *(token for form in forms[index:index + 128] for token in ("--query", form)),
        ])
        for index in range(0, len(forms), 128)
    ]
    rules = {row["id"] for result in mapping_results
             for section in ("records", "related_parents") for row in result[section]}
    if rules:
        available = run_json("scripts/plan9_blocks.py", ["search", "--kind", "rule", "--limit", 10000, *options])
        block_results.append({"status": "executable_rules",
                              "templates": [entry for entry in available["templates"]
                                            if rules.intersection(entry["corpus_ids"])]})
    return {
        "id": source["id"], "file": source_file, "symbol": source["symbol"],
        "source_sha256": digest(original), "query": query, "scope": scope, "facts": facts,
        "semantics": semantics, "cfg_gap": request.get("cfg_gap"), "instructions": instructions,
        "discovery": discovery,
        "templates": template_search, "blocks": block_results, "match": match, "mappings": mapping_results,
    }


def inspect(workspace, spec_path, output):
    started = time.monotonic()
    spec = read_json(workspace.path(spec_path))
    if spec.get("schema_version") != 1:
        raise WorkspaceError("Expected resource inspection version 1")
    task_plan, task, functions = task_context(workspace, spec["task_plan"], spec["task_id"])
    requests = spec["functions"]
    ids = [request["id"] for request in requests]
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(task["functions"]):
        raise WorkspaceError("Inspect one or more distinct functions owned by the task")
    data = {"schema_version": 1, "task_plan": spec["task_plan"], "task_id": task["id"],
            "base_commit": task_plan["base_commit"], "parent_tree": workspace.tree(spec["parent_tree"]),
            "go_version": spec["go_version"], "features": spec.get("features", []),
            "catalog": catalog_identity(),
            "functions": [collect_function(workspace, spec, task_plan, functions[item["id"]], item)
                          for item in requests]}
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
    ids = {item["id"] for outcome in observation["blocks"] for item in outcome["templates"]}
    if observation["match"]:
        ids.update(found_ids(observation["match"], "template_id"))
    return ids


def catalog_identity():
    paths = (
        "assets/plan9-arm64/index.json",
        "assets/plan9-arm64/blocks/index.json",
        "source-migration-scan/references/go-plan9-amd64-arm64-mapping.csv",
        "source-migration-scan/references/go-plan9-amd64-mnemonics.json",
    )
    return {name: sha256_file(SKILL / name) for name in paths}


def mapping_positions(observation):
    from plan9_blocks import DEFAULT_CSV
    from query_plan9_mapping import load_mnemonic_index, load_records, query_mnemonic

    records = load_records(DEFAULT_CSV)
    index = load_mnemonic_index(DEFAULT_CSV.with_name("go-plan9-amd64-mnemonics.json"), records)
    parents = {item["id"]: item["parent_id"] for item in records}
    positions = {}
    for line, text in observation["instructions"].items():
        accepted = set(index.get(query_mnemonic(text), ()))
        for rule in tuple(accepted):
            parent = parents[rule]
            while parent:
                accepted.add(parent)
                parent = parents[parent]
        positions[int(line)] = accepted
    return positions


def verify_dispositions(observation, function, executable):
    resources = function["resources"]
    if set(resources) != set(CLASSES):
        raise WorkspaceError("Record all three resource classes")
    lines = {int(line) for line in observation["instructions"]}
    regions = {region["region_id"]: region for region in (observation["match"] or {}).get("regions", [])}
    rules_by_line = mapping_positions(observation)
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
            positions = entry.get("source_lines", [])
            if not isinstance(positions, list) or any(type(n) is not int or n not in lines for n in positions):
                raise WorkspaceError("Resource positions must refer to inspected source instructions")
            if category == "mappings" and status == "reference" and entry.get("alternative"):
                require_reason({"reason": entry["alternative"]})
                if not positions or any(selected not in rules_by_line[line] for line in positions):
                    raise WorkspaceError("Locate the source forms for a deliberate mapping deviation")
                alternatives.update(positions)
            if status == "use":
                if category != "templates" and not positions:
                    raise WorkspaceError("An adopted block or mapping needs source locations")
                if category == "mappings":
                    if any(selected not in rules_by_line[line] for line in positions):
                        raise WorkspaceError("Rule was not found for each referenced source instruction")
                    choices = executable.get(selected, set())
                    if entry.get("block_id") not in choices:
                        raise WorkspaceError("Use the executable rule or register a model gap")
                if category == "templates":
                    template = next(item for item in observation["templates"]["candidates"] if item["id"] == selected)
                    if template["kind"] != "kernel":
                        raise WorkspaceError("Structure examples are references for the surrounding implementation")
                if category == "blocks":
                    if entry.get("region_id"):
                        region = regions[entry["region_id"]]
                        if not any(variant["template_id"] == selected and variant["status"] == "candidate"
                                   for family in region["families"] for variant in family["variants"]):
                            raise WorkspaceError("Selected block is not a ready match for the source region")
                covered.update(lines if category == "templates" else positions)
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
        found_blocks = resource_ids(observation, "blocks")
        amd64_gpr = r"(?:[ABCD]X|[BS]P|[SD]I|R(?:[0-9]|1[0-5]))"
        for line in set(positions) - alternatives:
            instruction = observation["instructions"][str(line)]
            supported = (
                ("crc32c-word" in found_blocks and
                 re.fullmatch(rf"CRC32L\s+{amd64_gpr}\s*,\s*{amd64_gpr}", instruction)),
                ("shift-right-u64" in found_blocks and
                 re.fullmatch(rf"SHRXQ\s+{amd64_gpr}\s*,\s*{amd64_gpr}\s*,\s*{amd64_gpr}", instruction)),
            )
            if any(supported):
                raise WorkspaceError(f"Source line {line} has an executable mapping; use it or record the alternative")
        covered.update(positions)
    if lines - covered:
        raise WorkspaceError(f"{observation['symbol']}: source instructions still lack a resource or gap: "
                             + ", ".join(map(str, sorted(lines - covered)[:20])))


def executable_rules():
    catalog = read_json(SKILL / "assets/plan9-arm64/blocks/index.json")
    result = {}
    for block in catalog["templates"]:
        if block["kind"] == "rule":
            for rule in block["corpus_ids"]:
                result.setdefault(rule, set()).add(block["id"])
    return result


def planned_uses(plan):
    return {(function["id"], category, item["id"], tuple(sorted(item.get("source_lines", []))))
            for function in plan["functions"] for category in CLASSES
            for item in function["resources"][category] if item["status"] == "use"}


def freeze_plan(workspace, spec_path):
    spec = read_json(workspace.path(spec_path))
    inspection = read_json(verify_ref(workspace, spec["inspection"]))
    if inspection["catalog"] != catalog_identity():
        raise WorkspaceError("Resource catalog changed after inspection")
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
    executable = executable_rules()
    for function in functions:
        item = observed[function["id"]]
        if item["facts"]:
            verify_ref(workspace, item["facts"])
        if item["semantics"]:
            verify_ref(workspace, item["semantics"])
        verify_dispositions(item, function, executable)
        for field in ("file", "symbol", "source_sha256"):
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
            "go": task_plan["build_context"]["go"], "cfg": task_plan.get("cfg"),
            "features": inspection["features"],
            "differential_tests": tests, "inputs": inputs, "write_paths": task["write_paths"]}
    uses = planned_uses(data)
    template_ids = {entry[2] for entry in uses if entry[1] == "templates"}
    block_ids = {entry[2] for entry in uses if entry[1] == "blocks"}
    block_ids.update(item["block_id"] for function in functions for item in function["resources"]["mappings"]
                     if item["status"] == "use")
    if mode == "instantiate":
        if template_ids != {generation["template_id"]} or block_ids or len(functions) != 1:
            raise WorkspaceError("Instantiation must match the selected whole function template")
    elif mode in {"compose", "candidate"}:
        if template_ids or not block_ids or set(generation["blocks"]) != block_ids:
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


def load_plan(workspace, path):
    plan = read_json(path)
    if (plan.get("schema_version") != 1 or plan.get("status") != "planned"
            or Path(plan["workspace"]).resolve() != workspace.root
            or path != workspace.path(f"asm_graph/resource-plans/{identifier(plan['candidate_id'])}/{plan['revision']}.json")):
        raise WorkspaceError("Use the sealed resource plan for this migration")
    inspection = read_json(verify_ref(workspace, plan["inspection"]))
    if inspection["catalog"] != catalog_identity():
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
    path = Path(path).resolve()
    plan = read_json(path)
    workspace = Workspace(plan["workspace"], plan["repo"])
    plan = load_plan(workspace, workspace.path(path))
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
    destination = workspace.path(args.output)
    if (workspace.repo == destination or workspace.repo in destination.parents
            or any((parent / ".git").exists()
                   for parent in (destination, *destination.parents) if workspace.root in parent.parents)):
        raise WorkspaceError("Generate into the isolated work directory")
    return {"sha256": sha256_file(path)}


def verify_used_resources(workspace, plan, plan_ref, use, result, manifest):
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
    for entry in use["uses"]:
        key = (entry["function_id"], entry["category"], entry["id"], tuple(sorted(entry.get("source_lines", []))))
        if key not in expected or key in observed:
            raise WorkspaceError("Actual resource use disagrees with planned resource locations")
        target = entry["target"]
        if target["file"] not in changes or not target["file"].endswith(".s"):
            raise WorkspaceError("Locate the actual resource in changed assembly")
        blob = workspace.git_bytes("cat-file", "blob", f"{result}:{target['file']}")
        start, lines = symbol_text(blob.decode("utf-8"), target["symbol"])
        first, last = target["first_line"], target["last_line"]
        if type(first) is not int or type(last) is not int or not start <= first <= last < start + len(lines):
            raise WorkspaceError("Resource target range must be inside the actual assembly symbol")
        snippet = "\n".join(lines[first - start:last - start + 1])
        if digest(snippet.encode()) != target.get("sha256"):
            raise WorkspaceError("Actual resource target digest differs from its result tree")
        if key[1] == "mappings":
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
        if item.get("target") and item["target"]["file"] not in changes:
            raise WorkspaceError("Model-written code must refer to a changed file")
        gap_keys.add(key)
    if gap_keys != {(item["id"], i) for item in plan["functions"] for i in range(len(item["model_gaps"]))}:
        raise WorkspaceError("Some model gaps have no actual disposition")


TASK_PLAN = "asm_graph/task-plan.json"


def check_record(workspace, spec, *, required=False):
    if "resource_plan" not in spec:
        if required or workspace.path(TASK_PLAN).exists():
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
    if spec.get("failure_log"):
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


def verify_archive(workspace, archive):
    evidence = archive.get("resources")
    if not evidence:
        raise WorkspaceError("Selected candidate has no checked resource plan and actual application record")
    plan_ref = evidence["plan"]
    plan = load_plan(workspace, verify_ref(workspace, plan_ref))
    use = read_json(verify_ref(workspace, evidence["use"]))
    if any(archive[key] != plan[key] for key in ("candidate_id", "revision", "parent_tree", "base_commit")):
        raise WorkspaceError("Archived resource plan belongs to a different candidate revision")
    manifest = read_json(verify_ref(workspace, archive["generator"]["manifest"])) if "generator" in archive else None
    verify_used_resources(workspace, plan, plan_ref, use, archive["result_tree"], manifest)
    return plan


def delivery_resources(workspace, selection, archives, *, required=False):
    """Reconcile planned and actually integrated resources for the release tree."""
    from plan9_tasks import validate_plan

    key = lambda item: (item["candidate_id"], item["revision"])
    task_path = workspace.path(TASK_PLAN)
    if not task_path.exists():
        if required or any("resources" in entry for entry in archives.values()):
            raise WorkspaceError("A managed delivery requires its phase 4 task plan")
        return None
    task_plan_ref = ref(workspace, task_path)
    task_plan = validate_plan(workspace, task_path)
    if task_plan["base_commit"] != selection["base_commit"]:
        raise WorkspaceError("Delivery and phase 4 task plan use different baselines")
    archived_plans = {}
    for entry in workspace.path("asm_graph/resource-plans").glob("*/*.json"):
        value = load_plan(workspace, workspace.path(entry))
        if value["task_plan"] != task_plan_ref:
            raise WorkspaceError("Candidate resource plan is not part of the current batch plan")
        archived_plans[key(value)] = (entry, value)
    excluded = {key(item): item for item in selection["excluded"]}
    omitted = set(archived_plans) - set(archives) - set(excluded)
    if omitted:
        raise WorkspaceError(f"List all unselected resource-plan revisions in excluded: {sorted(omitted)}")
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
        plan = verify_archive(workspace, archive)
        if pair not in archived_plans or plan["task_plan"] != task_plan_ref:
            raise WorkspaceError("Selected candidate is missing from the frozen migration plans")
        applied.update(item["id"] for item in plan["functions"])
    for pair, (entry, plan) in sorted(archived_plans.items()):
        archive = archives.get(pair)
        historic = workspace.path(f"reports/plan9-candidates/{pair[0]}/{pair[1]}/replay.json")
        prior = archive or (read_json(historic) if historic.is_file() else None)
        actual = None
        if prior and (prior.get("resources") or {}).get("use"):
            if not archive:
                verify_archive(workspace, prior)
            actual = read_json(verify_ref(workspace, prior["resources"]["use"]))
        candidate_status = ("selected" if archive else
                            "generation_failed" if prior and prior["status"] == "generation_failed" else
                            "excluded" if prior else "not_archived")
        for function in plan["functions"]:
            use = [item for item in actual["uses"] if item["function_id"] == function["id"]] if actual else []
            model = [item for item in actual["model_gaps"] if item["function_id"] == function["id"]] if actual else []
            rows.append({"function_id": function["id"], "symbol": function["symbol"],
                         "candidate_id": pair[0], "revision": pair[1], "plan": ref(workspace, entry),
                         "status": candidate_status, "reason": None if archive else excluded[pair]["reason"],
                         "failure": prior.get("failure_log") if prior else None,
                         "resources": function["resources"], "planned_gaps": function["model_gaps"],
                         "retained": function.get("retained", []),
                         "actual_use": use, "model_work": model})
    scope = {function for task in task_plan["tasks"] for function in task["functions"]}
    if (applied & dispositions.keys() or not dispositions.keys() <= scope
            or scope - applied - dispositions.keys()):
        raise WorkspaceError("Account for all scheduled source functions in the selected candidates or function dispositions")
    return {"task_plan": task_plan_ref, "candidates": rows, "function_dispositions": list(dispositions.values())}


def render_summary(report):
    """Render the resource section verbatim from checked delivery evidence."""
    lines = ["## 八、逐函数资源使用与候选历史", ""]
    categories = {"templates": "整函数模板", "blocks": "代码块", "mappings": "指令映射"}
    for item in report["candidates"]:
        lines.append(f"### {item['symbol']} · {item['candidate_id']} / {item['revision']}")
        lines.append("")
        lines.append(f"- 状态 `{item['status']}`" + (f" · {item['reason']}" if item["reason"] else ""))
        if item["failure"]:
            lines.append(f"- 生成失败证据 · `{item['failure']['path']}`")
        for source in item["retained"]:
            lines.append(f"- 保留原逻辑 · {source['reason']}")
        for category in CLASSES:
            for resource in item["resources"][category]:
                label = f" `{resource['id']}`" if "id" in resource else ""
                lines.append(f"- {categories[category]}{label} · {resource['status']} · {resource['reason']}")
        for record in item["actual_use"]:
            target = record["target"]
            lines.append(f"- 实际应用 `{record['id']}` · `{target['file']}` "
                         f"{target['symbol']} 第 {target['first_line']}–{target['last_line']} 行")
        for record in item["model_work"]:
            planned = item["planned_gaps"][record["index"]]
            source = ", ".join(map(str, planned["source_lines"])) or planned.get("integration", "")
            target = record.get("target")
            destination = target["file"] if target else record.get("disposition", "")
            lines.append(f"- 模型补写 · {source} · {destination} · {record['reason']}")
        lines.append("")
    for item in report["function_dispositions"]:
        lines.append(f"- `{item['function_id']}` · {item['status']} · {item['reason']}")
    return "\n".join(lines) + "\n"
