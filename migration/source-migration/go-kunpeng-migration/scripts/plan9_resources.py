"""Resource inspection, generation authorization and integration evidence for Plan 9."""

from copy import deepcopy
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
import re
import subprocess
import tempfile
import time
from types import SimpleNamespace

from plan9_workspace import Workspace, WorkspaceError, matches_cfg_source, read_json, ref, sha256_file, verify_ref, write_json
from plan9_assembly_files import assembly_source, checkout_environment, planned_assembly_selection
from plan9_block_facts import GPR, XMM, operand

SKILL = Path(__file__).resolve().parents[1]
CLASSES = ("templates", "blocks", "mappings")
STATUSES = {"use", "reference", "miss", "inapplicable", "gap", "covered"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
TEXT = re.compile(r"^[ \t]*TEXT\s+([^\s,]+)\s*\(SB\)", re.M)
INSTRUCTION = re.compile(r"^[A-Z][A-Z0-9]*\b")
ASSEMBLY_METADATA = {"DATA", "GLOBL", "PCDATA", "FUNCDATA"}
FORWARDING_OPS = {"B", "BL", "BLR", "BR", "CALL", "JMP", "NOP", "NOOP", "RET", "RETAA", "RETAB"}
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


def scoped_instructions(parsed, scope):
    instructions = {entry["line"]: entry["text"] for block in scope["blocks"] for entry in block["instructions"]}
    # A partial graph only proves the visited blocks. Keep other source forms visible.
    return {**parsed, **instructions} if scope["gaps"] else instructions


def source_line_rules(instructions, blocks, complete_order):
    """Qualify line-based replacement using the snapshot's full instruction order."""
    expanded = [entry for block in blocks for entry in block["instructions"]]
    counts = Counter(entry["line"] for entry in expanded)
    ambiguous = {line for line, count in counts.items() if count > 1}
    ambiguous.update(int(line) for line, text in instructions.items() if ";" in text)
    increments = set()
    if complete_order:
        previous = None
        for entry in expanded:
            if previous not in {"LOCK", "REP", "REPN", "XACQUIRE", "XRELEASE"}:
                increments.add(entry["line"])
            previous = entry["text"].split()[0]
    return ambiguous, increments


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


def inspect_declarations(workspace, tree, plan, sources):
    """Read bodyless declarations in the pinned source packages using the locked Go."""
    packages = defaultdict(list)
    for source in sources:
        packages[(Path(source["file"]).parent, source["goarch"])].append(source)
    if not packages:
        return {}
    scan = (read_json(verify_ref(workspace, plan["scan"])) if plan["schema_version"] == 2 else plan["scan"])
    context = plan["build_context"]
    go = context["go"]
    env = {**workspace.env, **context.get("env", {}), "GOOS": context["goos"],
           "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off"}
    host = {k: v for k, v in workspace.env.items() if k not in {"GOOS", "GOARCH", "GOEXPERIMENT"}}
    host.update(GO111MODULE="off", GOENV="off", GOWORK="off", GOTOOLCHAIN="local", GOPROXY="off",
                GOSUMDB="off", CGO_ENABLED="0", GOFLAGS="")
    tag_args = ["-tags=" + ",".join(context["tags"])] if context["tags"] else []
    declarations = {}
    with tempfile.TemporaryDirectory(dir=workspace.root, prefix="declarations-") as temp:
        checkout = workspace.checkout(tree, Path(temp) / "source")
        for (directory, arch), members in packages.items():
            path = checkout / directory
            if not path.is_relative_to(checkout) or path.resolve() != path:
                raise WorkspaceError("Use the frozen source package to read assembly-facing Go declarations")
            pkg_env = checkout_environment({**env, "GOARCH": arch}, workspace, checkout, path)
            listing = subprocess.run([go, "list", "-e", "-find", "-json", *tag_args, "."], cwd=path,
                                     env=pkg_env, capture_output=True, text=True)
            info = json.loads(listing.stdout) if listing.returncode == 0 else {}
            error = listing.stderr.strip() if listing.returncode else info.get("Error", {}).get("Err")
            folder = directory.as_posix()
            parsed = {}
            selected = [name for name in info.get("GoFiles", []) + info.get("CgoFiles", [])
                        if (directory / name).as_posix() not in scan.get("excluded", {})]
            if not error and selected:
                request = {"Root": str(checkout), "Dirs": [folder], "Selected": {folder: selected}}
                result = subprocess.run([go, "run", str(SKILL / "scripts/plan9_go_declarations.go")],
                                        cwd=temp, env=host, input=json.dumps(request), capture_output=True, text=True)
                parsed = json.loads(result.stdout) if result.returncode == 0 else {}
                error = result.stderr.strip() if result.returncode else "; ".join(parsed["diagnostics"].values())
            for source in members:
                name = asm_symbol_name(source["symbol"])
                matches = [row for row in parsed.get("declarations", {}).get(folder, []) if row["name"] == name]
                if error:
                    declarations[source["id"]] = {"status": "unavailable", "reason": error.replace(str(checkout), ".")}
                elif len(matches) == 1:
                    row = matches[0]
                    declarations[source["id"]] = {"status": "found", "signature": row["signature"],
                                                  "file": row["file"], "line": row["line"], "tree": tree}
                else:
                    declarations[source["id"]] = {"status": "ambiguous" if matches else "missing"}
        if (workspace.git_bytes("diff", "--name-only", "-z", cwd=checkout) or
                workspace.git_bytes("ls-files", "--others", "-z", cwd=checkout)):
            raise WorkspaceError("Go declaration selection changed the frozen source checkout")
    return declarations


def inspect_inputs(workspace, spec, task_plan, source, request, cfg_ref):
    source_file = source["file"]
    original = workspace.git_bytes("cat-file", "blob", f"{spec['parent_tree']}:{source_file}")
    checked_out = workspace.path(workspace.repo / source_file)
    checked_out.relative_to(workspace.repo)
    live = checked_out.read_bytes()
    if live.replace(b"\r\n", b"\n") != original.replace(b"\r\n", b"\n"):
        raise WorkspaceError(f"Inspect the frozen candidate tree, not changed source: {source_file}")
    query = request.get("query", "")
    declaration = request.get("declaration", {})
    requested_signature = request.get("signature")
    actual_signature = declaration.get("signature")
    if is_text(requested_signature) and actual_signature:
        from plan9_templates import signature_shape
        expected, actual = signature_shape(requested_signature), signature_shape(actual_signature)
        if expected is not None and actual is not None and expected != actual:
            raise WorkspaceError("Requested signature conflicts with the Go declaration in the frozen source build")
    signature = actual_signature or requested_signature
    if (not isinstance(query, str) or (requested_signature is not None and not is_text(requested_signature))
            or not (query.strip() or signature or request.get("semantic_search") or request.get("semantics"))):
        raise WorkspaceError("Expected a function contract query or a Go declaration")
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
        "asmflags": asmflags, "target_features_known": spec.get("target_features_known", "features" in spec),
        "go_version": spec["go_version"], "features": spec["features"],
        "query": query, "abi": request.get("abi", "ABI0"), "signature": signature,
        "semantic_search": bool(request.get("semantic_search")), "declaration": declaration,
        "region_queries": selectors, "cfg_gap": request.get("cfg_gap"),
    }


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


def read_semantics(workspace, reference, context):
    if not reference:
        return None
    review = read_json(verify_ref(workspace, reference))
    source = review.get("source", {})
    if (review.get("schema_version") != 1 or review.get("function_id") != context["id"]
            or not isinstance(source, dict) or source.get("file") != context["file"] or source.get("goarch") != context["goarch"]
            or source.get("sha256") != context["live_sha256"] or not isinstance(review.get("regions"), list)):
        raise WorkspaceError("Semantic review must match the inspected source identity and include a regions array")
    for entry in review["regions"]:
        if not isinstance(entry, dict) or not is_text(entry.get("id")):
            raise WorkspaceError("Semantic regions require IDs")
    if len({item["id"] for item in review["regions"]}) != len(review["regions"]):
        raise WorkspaceError("Semantic region IDs must be distinct")
    return review


def region_control_flow(function, blocks):
    """Describe actual cut edges with per-instruction positions, including in-block cuts."""
    from plan9_region_scope import known_successor

    entry_target = function["entry"]
    selected_blocks = {key[0] for key in blocks}
    cycles = [cycle for cycle in function["cycle_components"]
              if selected_blocks.intersection(cycle["blocks"])]
    flow = {"cycles": [cycle["id"] for cycle in cycles],
            "entries": [], "exits": [], "back_edges": [], "calls": [], "gaps": []}
    related = {edge_key(edge) for cycle in cycles for edge in cycle["gaps"] if "from" in edge}
    source_lines = {line for _, line in blocks}
    for diagnostic in function["gaps"]:
        if "from" not in diagnostic and diagnostic.get("line") in source_lines:
            flow["gaps"].append(diagnostic)
    points, known, active = {}, set(), set()
    for block in function["blocks"]:
        name, values = block["id"], []
        for index, instruction in enumerate(block["instructions"]):
            line = instruction["line"]
            position = f"{name}:{line}:{index}"
            values.append(position)
            known.add((name, line))
            if (name, line) in blocks:
                active.add(position)
        points[name] = values
    if blocks - known:
        raise WorkspaceError("Control-flow review contains source instructions absent from the scoped CFG")
    back_edges = {edge_key(edge) for loop in function["loop_hints"] for edge in loop["back_edges"]}

    def classify(edge):
        if edge["from"] in active and edge["to"] not in active:
            flow["exits"].append(edge)
        elif edge["from"] not in active and edge["to"] in active:
            flow["entries"].append(edge)

    classify({"from": None, "to": points[entry_target][0], "kind": "entry"})
    for values in points.values():
        for first, second in zip(values, values[1:]):
            classify({"from": first, "to": second, "kind": "within-block"})
    for source in function["edges"]:
        start, end = source["from"], known_successor(source)
        edge = {"from": points[start][-1], "to": points[end][0] if end else None, "kind": source["kind"]}
        if source.get("target"):
            edge["target"] = source["target"]
        if edge["kind"] == "call":
            if edge["from"] in active:
                flow["calls"].append(edge)
                if source.get("unresolved_reason"):
                    flow["gaps"].append({**edge, "reason": source["unresolved_reason"]})
            continue
        classify(edge)
        if edge_key(source) in back_edges and (
                edge["from"] in active or edge["to"] in active):
            flow["back_edges"].append(edge)
        if source.get("unresolved_reason") and (edge["from"] in active or edge_key(source) in related):
            flow["gaps"].append({**edge, "reason": source["unresolved_reason"]})
    return flow


def edge_key(edge):
    return tuple(edge.get(name) for name in ("from", "to", "kind", "line", "target"))


def region_positions(region, function):
    """Keep reviewed lines attached to their blocks, including same-line instructions."""
    if not isinstance(region.get("blocks"), list):
        raise WorkspaceError("A CFG region review requires its basic block IDs")
    selected = set(region["blocks"])
    lines = {(block["id"], instruction["line"]) for block in function["blocks"] if block["id"] in selected
             for instruction in block["instructions"]}
    explicit = region.get("source_lines")
    if explicit is None:
        return lines
    if (not isinstance(explicit, list) or not explicit or any(type(line) is not int for line in explicit)
            or len(set(explicit)) != len(explicit) or not set(explicit) <= {line for _, line in lines}):
        raise WorkspaceError("Reviewed source lines must belong to the CFG blocks of the region")
    locations = {(block["id"], instruction["line"]) for block in function["blocks"]
                 for instruction in block["instructions"] if instruction["line"] in explicit}
    if any(block not in selected for block, _ in locations):
        raise WorkspaceError("A reviewed source line contains instructions in another CFG block")
    return locations


def known_positions(function, lines):
    return {(block["id"], item["line"]) for block in function["blocks"] for item in block["instructions"]
            if item["line"] in lines}


def needs_flow_review(flow):
    return (flow["cycles"] or flow["gaps"] or flow["calls"]
            or any(edge["kind"] == "within-block" for key in ("entries", "exits") for edge in flow[key]))


def region_match(workspace, current, graph, scope, catalog, features, version, prior):
    from plan9_region_match import match_regions

    if not current or not scope:
        return None
    previous = {}
    if prior and prior.get("semantics") and prior["match"]:
        old = read_json(verify_ref(workspace, prior["semantics"]))
        results = {item["region_id"]: item for item in prior["match"]["regions"]}
        previous = {(old["function_id"], region["id"]): (region, results[region["id"]])
                    for region in old["regions"] if region["id"] in results}
    structured = {**current, "regions": [region for region in current["regions"] if region.get("blocks")]}
    match = match_regions(catalog, graph, scope, [structured], features=features,
                          version=version, previous=previous)
    function = scope["functions"][0]
    records = {item["id"]: item for item in current["regions"]}
    for item in match["regions"]:
        if item["status"] != "out_of_scope" and "control_flow" not in item:
            region = records[item["region_id"]]
            flow = region_control_flow(function, region_positions(region, function))
            item["control_flow"] = flow
            if needs_flow_review(flow):
                try:
                    verify_region_flow(region, flow)
                except WorkspaceError as exc:
                    item["control_flow_review"] = {"status": "pending", "reason": str(exc)}
                else:
                    item["control_flow_review"] = {"status": "reviewed"}
    if function["gaps"]:
        match["source_based_flow"] = {
            region["id"]: region_control_flow(function, points)
            for region in current["regions"] if not region.get("blocks")
            and (points := known_positions(function, region.get("source_lines", [])))
        }
    return match


def whole_template_reviews(current):
    contract = (current or {}).get("contract")
    reviews = contract.get("templates") if isinstance(contract, dict) else None
    return reviews if isinstance(reviews, dict) else {}


def region_search_terms(region):
    """Only operation descriptors and fact values carry meaning; IDs and source citations locate them."""
    for key in ("family", "pattern", "template_id"):
        if isinstance(region.get(key), str):
            yield region[key]
    for fact in region.get("semantic_facts", {}).values():
        if isinstance(fact, dict) and isinstance(fact.get("value"), str):
            yield fact["value"]
    # Automatic handoffs already unwrap the value of each proved fact.
    yield from (value for value in region.get("facts", {}).values() if isinstance(value, str))


def inspect_loop_templates(loops, current, catalog, features, go_version, *, proposals=()):
    """Search by loop behavior; require a separate boundary/state review to instantiate."""
    from plan9_templates import candidate_contract, compatible

    reviews = {region["id"]: region for region in (current or {}).get("regions", [])}
    detected = {proposal["id"]: proposal for proposal in proposals}
    filters = SimpleNamespace(feature=features, go_version=go_version, kind="kernel")
    software = SimpleNamespace(feature=None, go_version=go_version, kind="kernel")
    available = [asset for asset in catalog["templates"] if compatible(asset, software)]
    for loop in loops:
        review = reviews.get(loop["region_id"], {})
        terms = [effect["kind"] for effect in loop["effects"]]
        terms.extend(region_search_terms(review))
        for child in loop["children"]:
            child_id = child["region_id"]
            for record in (child, detected.get(child_id, {}), reviews.get(child_id, {})):
                terms.extend(region_search_terms(record))
        tokens = set(re.findall(r"[a-z]{3,}", " ".join(terms).lower())) - {"loop", "block", "local", "complete"}
        hits, matched = [], []
        for asset in available:
            verdict = review.get("templates", {}).get(asset["id"], {})
            if not compatible(asset, filters) and verdict.get("status") != "matched":
                continue
            text = " ".join([asset["id"], asset["semantic"], *asset["keywords"]]).lower()
            words = sorted(tokens.intersection(re.findall(r"[a-z]{3,}", text)))
            if not words and not verdict:
                continue
            hits.append({"id": asset["id"], "terms": words, "signature": asset["signature"]})
            if verdict.get("status") == "matched":
                proof = template_review(review, asset["id"], ("signature", "boundary", "effects"))
                if (set(review.get("blocks", [])) != set(loop["blocks"]) or
                        set(review.get("source_lines", loop["source_lines"])) != set(loop["source_lines"])):
                    raise WorkspaceError("A complete loop template review must cover every parent block and instruction")
                matched.append({**candidate_contract(asset), "contract_review": proof})
        yield {**loop, "requires_sve": bool(review.get("sve")),
               "template_search": sorted(hits, key=lambda h: (-len(h["terms"]), h["id"])),
               "matched_templates": matched}


def semantic_sve_regions(current, match, observed):
    """Register confirmed whole kernels and local directions, including template-free regions."""
    from plan9_tasks import declared_source_region, strings

    matches = {item["region_id"]: item for item in (match or {}).get("regions", [])}
    instructions = set(map(int, observed["instructions"]))
    found = []
    reviews = whole_template_reviews(current)
    template_search = observed.get("templates", {})
    for template in (*template_search.get("candidates", []), *template_search.get("isa_filtered", [])):
        if template["kind"] != "kernel" or "sve" not in template["features"]:
            continue
        template_id = template["id"]
        review = reviews.get(template_id)
        status = review.get("status") if isinstance(review, dict) else None
        if status == "matched":
            proof = template_review(current["contract"], template_id, ("signature", "boundary", "effects"))
            evidence = " / ".join(proof.values())
        elif (status == "inapplicable" and review.get("mismatch") in ("signature", "boundary", "effects")
              and is_text(review.get("reason"))):
            evidence = f"{review['mismatch']}: {review['reason']}"
        else:
            status, evidence = "pending", "Review the catalog hit against the pinned source contract"
        item = declared_source_region({"function_id": observed["id"], "region_id": "whole-function-" + template_id,
                                      "source_lines": sorted(instructions), "evidence": evidence}, observed["id"], instructions)
        if status == "matched" and "covered_regions" in review:
            item["covered_regions"] = strings(review["covered_regions"], "region covered by the whole template")
        found.append({**item, "template_id": template_id, "scope": "whole_function", "contract_status": status,
                      "semantics": observed.get("semantics"), "generation_route": "instantiate",
                      "required_features": template["features"],
                      "next_action": "instantiate" if status == "matched" else "review_template_contract"})
    loop_ids = {loop["region_id"] for loop in observed.get("loop_candidates", [])}
    for region in (current or {}).get("regions", []):
        region_id = region["id"]
        if region_id in loop_ids:
            continue  # Already has its own independent generation route.
        variants = [(family, variant) for family in matches.get(region_id, {}).get("families", [])
                    for variant in family["variants"] if variant["isa"] == "sve"]
        if "sve" not in region and not variants:
            continue
        evidence = (region["sve"] if "sve" in region
                    else region["semantic_facts"]["operation"]["evidence"])
        lines = region.get("source_lines")
        if lines is None and observed["scope"] and region.get("blocks"):
            positions = region_positions(region, observed["scope"]["functions"][0])
            lines = sorted({line for _, line in positions})
        item = declared_source_region({"function_id": observed["id"], "region_id": region_id,
                                      "source_lines": lines, "evidence": evidence}, observed["id"], instructions)
        if region.get("blocks"):
            item["blocks"] = region["blocks"]
        if not variants:
            found.append(item)
        for family, variant in variants:
            found.append({**item, "template_id": variant["template_id"], "family": family["family"],
                          "prerequisites": variant["prerequisites"]})
    return found


def detected_cfg_regions(observed):
    from plan9_regional import automatic_opportunities

    for item in automatic_opportunities(observed):
        lines = {row["line"] for row in item.get("evidence", []) if "line" in row}
        if not lines:
            lines = {line for _, line in region_positions(item, observed["scope"]["functions"][0])}
        yield {**{key: item[key] for key in ("function_id", "region_id", "family", "template_id", "blocks",
                                             "prerequisites", "next_action", "generation_route") if key in item},
               "source_lines": sorted(lines), "source_sha256": observed["context"]["live_sha256"],
               "cfg": observed["context"]["cfg"], "evidence": item.get("pattern", item["family"])}


def declared_sve_regions(workspace, base, source, *, discoveries=(), references=(), task_plan=None):
    """Union the sealed handoff with append-only CFG and semantic discoveries."""
    from plan9_tasks import require_active_plan, task_plan_lock

    directory = workspace.path(Path("asm_graph/sve-regions") / base / digest(source["id"].encode()))
    if directory.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep SVE discovery evidence outside the candidate repository")
    if discoveries:
        for reference in references:
            verify_ref(workspace, reference)
        record = {"base_commit": base, "function_id": source["id"], "references": references,
                  "task_plan": task_plan, "regions": discoveries}
        name = digest(json.dumps(record, sort_keys=True, ensure_ascii=False).encode()) + ".json"
        with task_plan_lock(workspace):
            require_active_plan(workspace, task_plan)
            directory.mkdir(parents=True, exist_ok=True)
            if not (directory / name).exists():
                write_json(directory / name, record)
    regions = {(item["region_id"], item.get("template_id")): item for item in source.get("sve_regions", [])}
    # A reviewed mismatch resolves only a keyword hit. A confirmed path is permanent.
    priority = {"pending": 0, "inapplicable": 1, "matched": 2}
    for path in sorted(directory.glob("*.json")):
        record = read_json(path)
        name = digest(json.dumps(record, sort_keys=True, ensure_ascii=False).encode())
        if path.stem != name or record["base_commit"] != base or record["function_id"] != source["id"]:
            raise WorkspaceError("SVE discovery record differs from its source identity or content digest")
        for reference in record["references"]:
            verify_ref(workspace, reference)
        for item in record["regions"]:
            key = item["region_id"], item.get("template_id")
            existing = regions.get(key)
            if (existing is None
                    or priority.get(item.get("contract_status"), 2) > priority.get(existing.get("contract_status"), 2)):
                regions[key] = item
            elif item.get("cfg") and not existing.get("cfg"):
                # When Stage 2 already named this region, retain the pinned CFG
                # provenance added by later inspection without replacing its scope or status.
                regions[key] = {**existing, "cfg": item["cfg"], "source_sha256": item["source_sha256"]}
    return [item for item in regions.values() if item.get("contract_status") != "inapplicable"]


def collect_function(workspace, source, live, context, graph, cfg_data, request, catalog, previous):
    import plan9_blocks as blocks
    import plan9_templates as templates
    from plan9_block_facts import pin_facts, read_regular, run as block_facts
    from plan9_region_analysis import analyze_regions
    from plan9_region_discovery import discover_regions
    from plan9_region_scope import trace_scope

    features, go_version = context["features"], context["go_version"]
    block_catalog, corpus, index, mnemonics = catalog
    selectors = context["region_queries"]
    semantics = request.get("semantics")
    old = previous.get("context", {}) if previous else {}
    function = next((entry for entry in graph["functions"] if entry["id"] == source["id"]), None) if graph else None
    search_keys = {"query", "region_queries", "abi", "signature", "features", "cfg_gap", "semantic_search", "declaration"}
    same_source = all(old.get(key) == value for key, value in context.items() if key not in search_keys)
    if same_source:
        scope, facts, discovery = (previous[key] for key in ("scope", "facts", "discovery"))
        instructions = previous["instructions"]
        if facts:
            verified = verify_ref(workspace, facts)
            facts = ref(workspace, pin_facts(workspace.root, read_regular(verified)))
    else:
        scope = facts = discovery = None
        parsed = source_instructions(live.decode("utf-8"), source["symbol"])
        instructions = parsed
        if function and matches_cfg_source(live, graph["source_sha256"].get(source["file"])):
            scope = trace_scope(graph, source["id"])
            discovery = discover_regions(graph, scope)
            instructions = scoped_instructions(parsed, scope["functions"][0])
            found = block_facts(SimpleNamespace(cfg=workspace.path(context["cfg"]["path"]), function=source["id"],
                                                project_root=workspace.repo, work_dir=workspace.root),
                                cfg_data=cfg_data, cfg=graph)
            facts = ref(workspace, found["facts"])
    observation = {"instructions": {str(line): text for line, text in sorted(instructions.items(), key=lambda item: int(item[0]))},
                   "goarch": source["goarch"]}
    same_features = same_source and old["features"] == features
    current = read_semantics(workspace, semantics, context)
    contract = (current or {}).get("contract")
    contract = contract if isinstance(contract, dict) else {}
    reviewed_signature = contract.get("signature")
    if not context["signature"] and isinstance(reviewed_signature, str) and templates.signature_shape(reviewed_signature):
        context["signature"] = reviewed_signature
    if (same_features and previous.get("semantics") == semantics
            and all(old.get(key) == context[key] for key in ("query", "abi", "signature", "semantic_search", "declaration", "region_queries"))):
        template_search = previous["templates"]
    else:
        contract_facts = contract.get("semantic_facts", {})
        terms = [str(fact["value"]) for key, fact in contract_facts.items() if isinstance(fact, dict)
                 and "value" in fact and (context["signature"] or key == "operation")]
        if is_text(contract.get("query")):
            terms.append(contract["query"])
        # Local evidence can rank a signature-compatible function. A local operation
        # alone cannot establish that the entire function implements that operation.
        if context["semantic_search"] and context["signature"]:
            terms.extend(context["region_queries"])
        query = " ".join([context["query"], *terms])
        filters = SimpleNamespace(query=query, abi=context["abi"], signature=context["signature"],
                                  semantic_search=context["semantic_search"] or bool(terms),
                                  go_version=go_version, feature=features)
        template_search = templates.search(index, filters)
        # Exact IDs reviewed against this source are also semantic search inputs.
        # Narrower free text must never remove them; target/toolchain constraints still apply.
        reviews = whole_template_reviews(current)
        hits = {item["id"] for item in template_search["candidates"]}
        for item in index["templates"]:
            review = reviews.get(item["id"])
            if (item["id"] in hits or item["kind"] != "kernel" or "sve" not in item["features"]
                    or not isinstance(review, dict) or review.get("status") not in ("matched", "inapplicable")):
                continue
            if templates.compatible(item, filters):
                template_search["candidates"].append(templates.candidate_contract(item))
            elif review["status"] == "matched":
                # Source equivalence survives an ISA correction. Keep the semantic evidence out of executable hits.
                without_isa = SimpleNamespace(**{**vars(filters), "feature": None})
                if templates.compatible(item, without_isa):
                    template_search.setdefault("isa_filtered", []).append(templates.candidate_contract(item))
                else:
                    raise WorkspaceError(f"Confirmed SVE template {item['id']} conflicts with the inspected ABI, "
                                         "signature or Go version; reconcile the inspection with the source review")
    cached_blocks = dict(zip(old["region_queries"], previous["blocks"])) if same_features else {}
    block_results = [cached_blocks[term] if term in cached_blocks else blocks.search(
        block_catalog, corpus, SimpleNamespace(query=term, kind="block", corpus_id=None,
                                               go_version=go_version, feature=features,
                                               limit=len(block_catalog["templates"]))
    ) for term in selectors]
    if same_features:
        mapping_results, rules = previous["mappings"], previous["executable_rules"]
    else:
        mapping_results, rules = inspect_mappings(
            observation, block_catalog, corpus, mnemonics, features, go_version,
            source_blocks=function["blocks"] if scope else (),
            complete_order=scope is not None and not scope["functions"][0]["gaps"],
        )
    if scope is None:
        require_reason({"reason": context["cfg_gap"]})
        if not selectors and not current:
            raise WorkspaceError("A CFG fallback requires source-based region queries")
    automatic_regions = None
    if scope is not None:
        automatic_regions = previous.get("automatic_regions") if same_features else None
        if automatic_regions is None:
            automatic_regions = analyze_regions(block_catalog, graph, scope, features=features,
                                                version=go_version, discovery=discovery)
    result = {
        **observation, "id": source["id"], "file": source["file"], "symbol": source["symbol"],
        "source_sha256": context["source_sha256"], "query": context["query"], "scope": scope,
        "facts": facts, "cfg_gap": context["cfg_gap"], "discovery": discovery, "context": context,
        "templates": template_search, "blocks": block_results, "mappings": mapping_results,
        "executable_rules": rules, "semantics": semantics,
        "automatic_regions": automatic_regions,
        "match": region_match(workspace, current, graph, scope, block_catalog, features,
                              go_version, previous if same_features else None),
    }
    if source.get("loop_candidates"):
        result["loop_candidates"] = list(inspect_loop_templates(
            source["loop_candidates"], current, index, features, go_version,
            proposals=(discovery or {}).get("proposals", [])))
    result["sve_regions"] = semantic_sve_regions(current, result["match"], result)
    return result, old == context, same_source and bool(facts)


def inspect(workspace, spec_path, output, *, execute_sve=None):
    """Persist retrieval evidence. Execution requires a separate sealed resource plan."""
    import plan9_blocks as blocks
    import plan9_templates as templates
    from plan9_tasks import planned_features, require_active_plan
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
    target_features = planned_features(workspace, task_plan)
    spec["target_features_known"] = target_features is not None or "features" in spec
    spec["features"] = templates.hardware_features(spec.get("features", target_features or []))
    if target_features is not None and set(spec["features"]) != set(target_features):
        raise WorkspaceError("Regional inspection must use the planned target features")
    build_cwd = workspace.path(workspace.repo / spec.get("build_cwd", "."))
    if not build_cwd.is_relative_to(workspace.repo):
        raise WorkspaceError("Inspect the actual build package inside the migration repository")
    spec["toolchain"], _, _, _ = templates.assembler_context(SimpleNamespace(
        go=task_plan["build_context"]["go"], build_cwd=build_cwd,
        asmflag=spec.get("asmflags", task_plan["build_context"].get("asmflags", [])),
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
            "functions": [], "reused_functions": [], "reused_facts_functions": []}
    if task_plan.get("runtime_context"):
        data["runtime_context"] = task_plan["runtime_context"]
    declarations = inspect_declarations(workspace, spec["parent_tree"], task_plan,
                                        [functions[row["id"]] for row in requests])
    for item in requests:
        if item["id"] in declarations:
            item = {**item, "declaration": declarations[item["id"]]}
        source = functions[item["id"]]
        live, context = inspect_inputs(workspace, spec, task_plan, source, item, cfg_ref)
        observed, reused, static_reused = collect_function(workspace, source, live, context, graph, cfg_data,
                                                          item, catalog, previous.get(source["id"]))
        if task.get("business_entries"):
            observed["business_entries"] = [entry for entry in task["business_entries"] if item["id"] in entry["functions"]]
        directions = list(detected_cfg_regions(observed))
        references = ([cfg_ref] if directions else []) + (
            [observed["semantics"]] if observed["semantics"] and observed["sve_regions"] else [])
        observed["sve_regions"] = declared_sve_regions(
            workspace, task_plan["base_commit"], source, discoveries=directions + observed["sve_regions"],
            references=references, task_plan=spec["task_plan"],
        )
        data["functions"].append(observed)
        if reused:
            data["reused_functions"].append(source["id"])
        if static_reused:
            data["reused_facts_functions"].append(source["id"])
    data["elapsed_seconds"] = round(time.monotonic() - started, 6)
    reference = artifact(workspace, output, data)
    result = {"status": "inspected", "inspection": reference}
    if task_plan.get("sve_execution_version") == 1:
        from plan9_sve_execution import register_inspection

        register_inspection(workspace, spec["task_plan"], reference)
    return result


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
    for hit in (observation.get("automatic_regions") or {}).get("regions", []):
        ids.update(found_ids(hit["kernel_match"], "template_id"))
    if observation["match"]:
        ids.update(found_ids(observation["match"], "template_id"))
    return ids


def catalog_identity():
    # A side-installed verifier can retain the original generator as a symlink.
    # Recompute its catalog with that exact release's own inventory. Receipt
    # and inspection checks still compare every digest to their sealed values.
    generator = Path(__file__).parent / "plan9_sve_execution.py"
    if generator.is_symlink():
        origin = generator.resolve(strict=True).with_name("plan9_resources.py")
        if origin.resolve(strict=True) != Path(__file__).resolve():
            import importlib.util
            source = importlib.util.spec_from_file_location("_pinned_plan9_resources", origin)
            module = importlib.util.module_from_spec(source)
            source.loader.exec_module(module)
            sealed = module.catalog_identity()
            # Only the controllers of inspection, queueing and verification
            # may differ. Live templates, search data and emitting tools must
            # still be byte-for-byte the catalog used to generate the artifact.
            controllers = {"scripts/plan9_resources.py", "scripts/plan9_regional.py",
                           "scripts/plan9_generation_queue.py"}
            for name, expected in sealed.items():
                if name not in controllers and sha256_file(SKILL / name) != expected:
                    raise WorkspaceError("Side-installed verifier has changed a frozen catalog file: " + name)
            return sealed
    paths = list((SKILL / "assets/plan9-arm64").rglob("*.tmpl"))
    paths.extend(SKILL / name for name in (
        "assets/plan9-arm64/index.json",
        "assets/plan9-arm64/blocks/index.json",
        "source-migration-scan/references/go-plan9-amd64-arm64-mapping.csv",
        "source-migration-scan/references/go-plan9-amd64-mnemonics.json",
        "source-migration-scan/scripts/query_plan9_mapping.py",
        "scripts/plan9_resources.py", "scripts/plan9_templates.py", "scripts/plan9_blocks.py",
        "scripts/plan9_sve_syntax.py", "scripts/plan9_go_declarations.go", "scripts/plan9_callable.py", "scripts/plan9_assembly_files.py",
        "scripts/plan9_block_facts.py", "scripts/plan9_region_scope.py", "scripts/plan9_loop_scopes.py",
        "scripts/plan9_region_discovery.py", "scripts/plan9_indexed_reads.py", "scripts/plan9_region_match.py",
        "scripts/plan9_region_analysis.py", "scripts/plan9_prefix_proof.py", "scripts/plan9_lookup_proof.py",
        "scripts/plan9_migration_handoff.py",
        "scripts/plan9_last_byte_proof.py", "scripts/plan9_printable_proof.py", "scripts/plan9_signed_max_proof.py",
        "scripts/plan9_word_prefix_proof.py",
        "scripts/plan9_candidate.py", "scripts/plan9_regional.py", "scripts/plan9_sve_execution.py", "scripts/plan9_generation_queue.py", "scripts/plan9_generation_inventory.py", "scripts/plan9_model_slots.py",
    ))
    return {path.relative_to(SKILL).as_posix(): sha256_file(path) for path in sorted(paths)}


def inspect_mappings(observation, catalog, corpus, index, features, version, *,
                     source_blocks=None, complete_order=False):
    from plan9_templates import go_version
    from query_plan9_mapping import lookup_result, query_mnemonic

    if observation["goarch"] != "amd64":
        return [], []
    instructions = observation["instructions"]
    # Corpus statistics pass individual expanded instructions keyed by ordinal.
    # Candidate plans own physical source lines and cannot adopt a partial line.
    ambiguous, increments = (source_line_rules(instructions, source_blocks, complete_order)
                             if source_blocks is not None else (set(), None))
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
                if ambiguous.intersection(source_lines):
                    continue
                if rule == "increment-u32" and increments is not None and line not in increments:
                    continue
                if source_form(rule, identifier, source_lines, instructions):
                    rules.append({"id": rule, "corpus_id": identifier, "source_lines": source_lines,
                                  "source_forms": source_forms(source_lines, observation)})
    return [lookup], rules


def mapping_positions(observation):
    forms = {entry["source_form"]: set(entry["record_ids"] + entry["parent_ids"])
             for lookup in observation["mappings"] for entry in lookup["forms"]}
    return {int(line): forms.get(text, set()) for line, text in observation["instructions"].items()}


def template_review(container, template_id, fields):
    reviews = container.get("templates") if isinstance(container, dict) else None
    review = reviews.get(template_id) if isinstance(reviews, dict) else None
    if (not isinstance(review, dict) or review.get("status") != "matched"
            or not all(is_text(review.get(field)) for field in fields)):
        raise WorkspaceError(f"Adopting {template_id} requires a pinned contract review for {', '.join(fields)}")
    return {field: review[field] for field in fields}


def edge_inventory(edges):
    if not isinstance(edges, list) or any(not isinstance(edge, dict) for edge in edges):
        raise WorkspaceError("Control-flow edge reviews require an array of exact inspected edge objects")
    return Counter(json.dumps(edge, sort_keys=True, ensure_ascii=False) for edge in edges)


def compare_region_edges(review, flow):
    for key in ("entries", "exits", "back_edges", "calls"):
        if edge_inventory(review.get(key, [])) != edge_inventory(flow[key]):
            raise WorkspaceError(f"Reviewed {key} must account for the complete inspected region boundary")
    resolved = review.get("resolved_gaps", [])
    if (not isinstance(resolved, list) or any(not isinstance(item, dict) or not is_text(item.get("evidence"))
                                              for item in resolved)
            or edge_inventory([item.get("gap") for item in resolved]) != edge_inventory(flow["gaps"])):
        raise WorkspaceError("Each related CFG gap needs a matching source or caller explanation before adoption")


def verify_region_flow(region, flow, *, source_based=False):
    review = region.get("control_flow")
    if region.get("unresolved") or not isinstance(review, dict) or not all(
            is_text(review.get(key)) for key in ("loop_carried", "evidence")):
        raise WorkspaceError("Region adoption requires reviewed boundary edges and loop-carried state")
    if source_based:
        for key in ("entries", "exits", "back_edges"):
            edges = review.get(key)
            if not isinstance(edges, list) or (key == "entries" and not edges) or not all(map(is_text, edges)):
                raise WorkspaceError("Source-based region review requires source descriptions for entries, exits and back edges")
        if flow:
            if not isinstance(review.get("cfg_edges"), dict):
                raise WorkspaceError("Review known CFG edges separately when supplementing missing source instructions")
            compare_region_edges(review["cfg_edges"], flow)
    elif flow:
        compare_region_edges(review, flow)
    return {**review, "cycles": flow["cycles"] if flow else [], "source_based": source_based}


def verify_block_contract(observation, reviewed_regions, matched_regions, entry, positions):
    selected, region_id = entry["id"], entry.get("region_id")
    if entry.get("fixed_kernel_trial"):
        from plan9_candidate import WRAPPERS

        # The fixed generator checks this same exact match again. Its host conditions
        # remain obligations of the entry trial, even when its detached kernel is eligible.
        for item in (observation.get("automatic_regions") or {}).get("regions", []):
            match = item["kernel_match"]
            if (selected not in WRAPPERS or match.get("region_id") != region_id
                    or match.get("function_id") != observation["id"] or match.get("status") != "matched"
                    or sorted({row["line"] for row in item["evidence"]}) != positions):
                continue
            eligible = any(v["template_id"] == selected and v["status"] == "candidate"
                           for family in match["families"] if family["status"] == "matched" for v in family["variants"])
            if eligible:
                return {"region_id": region_id, "cfg": observation["context"]["cfg"], "kernel_match": match,
                        "host_blockers": item.get("host_blockers", [])}
    review = reviewed_regions.get(region_id)
    if not review or review.get("reuse") != "eligible" or review.get("unresolved"):
        raise WorkspaceError("Adopting a code block requires its pinned, eligible region contract")
    match = matched_regions.get(region_id)
    if match and match["status"] == "out_of_scope":
        raise WorkspaceError("Code block locations must belong to the reachable CFG scope")

    flow = None
    scope = observation["scope"]["functions"][0] if observation["scope"] else None
    source_based = not (scope and review.get("blocks"))
    if not source_based:
        reviewed_positions = region_positions(review, scope)
        actual_positions = known_positions(scope, positions)
        if actual_positions != reviewed_positions or set(positions) != {line for _, line in reviewed_positions}:
            raise WorkspaceError("Planned block locations must match the exact reviewed source region")
        flow = match["control_flow"]
    else:
        if scope and not scope["gaps"]:
            raise WorkspaceError("Use CFG block IDs when a complete source graph is available")
        if (not isinstance(review.get("source_lines"), list) or not review["source_lines"]
                or any(type(line) is not int for line in review["source_lines"])
                or sorted(review["source_lines"]) != positions):
            raise WorkspaceError("A source-based block review must locate the exact planned source lines")
        if scope:
            cfg_positions = known_positions(scope, positions)
            if set(positions) == {line for _, line in cfg_positions}:
                raise WorkspaceError("Use CFG block IDs for a region fully covered by the known source graph")
            if cfg_positions:
                flow = region_control_flow(scope, cfg_positions)

    ready = match and any(variant["template_id"] == selected and variant["status"] == "candidate"
                          for family in match["families"] for variant in family["variants"])
    proof = {"semantics": observation["semantics"], "region_id": region_id}
    if not ready:
        asset = next((row for outcome in observation["blocks"] for row in outcome["templates"]
                      if row["id"] == selected), None)
        if not asset or (not source_based and "region_match" in asset):
            raise WorkspaceError("Selected block is not a ready match for the source region")
        proof.update(template_review(review, selected, ("evidence",)))
    if source_based or needs_flow_review(flow):
        proof["control_flow"] = verify_region_flow(review, flow, source_based=source_based)
    return proof


def later_layer_coverage(observation, function, owners, regions, reviewed, mappings):
    """Attach lower matches to the adopted source owner without changing search output."""
    known = {"blocks": {}, "mappings": mappings}
    block_hits = resource_ids(observation, "blocks")
    scope = observation["scope"]["functions"][0] if observation["scope"] else None
    for region_id, review in reviewed.items():
        match = regions.get(region_id)
        variants = {variant["template_id"] for family in (match or {}).get("families", [])
                    for variant in family["variants"] if variant["status"] == "candidate"}
        asset_reviews = review.get("templates", {})
        assets = block_hits.intersection(asset_reviews) if isinstance(asset_reviews, dict) else set()
        if match and match["status"] != "out_of_scope":
            positions = {line for _, line in region_positions(review, scope)}
        else:
            positions = set(review.get("source_lines", [])) if not review.get("blocks") else set()
        for line in positions:
            known["blocks"].setdefault(line, set()).update(variants | assets)

    covered = {}
    for category in ("blocks", "mappings"):
        lines = set()
        for line, matches in known[category].items():
            owner = owners.get(line)
            if owner and matches and CLASSES.index(owner[0]) < CLASSES.index(category):
                lines.add(line)
                covered.setdefault((category, owner, tuple(sorted(matches))), []).append(line)
        entirely_covered = bool(lines) and lines == {line for line, matches in known[category].items() if matches}
        for entry in function["resources"][category]:
            positions = set(entry.get("source_lines", []))
            covered_entry = positions <= lines if positions else entirely_covered
            if entry["status"] == "covered" and not covered_entry:
                raise WorkspaceError("Covered resources need an adopted higher-level owner for their matched source positions")
            if covered_entry and entry["status"] in {"miss", "inapplicable"}:
                entry["status"] = "covered"
                entry["reason"] = "更高层资源已覆盖本候选中检索命中的源位置"
    return [{"category": category, "covered_by": {"category": owner[0], "id": owner[1]},
             "ids": list(matches), "source_lines": sorted(lines)}
            for (category, owner, matches), lines in sorted(covered.items())]


def verify_dispositions(observation, function, semantics=None):
    resources = function["resources"]
    if set(resources) != set(CLASSES):
        raise WorkspaceError("Record all three resource classes")
    lines = {int(line) for line in observation["instructions"]}
    regions = {region["region_id"]: region for region in (observation["match"] or {}).get("regions", [])}
    reviewed = {region["id"]: region for region in (semantics or {}).get("regions", [])}
    rules_by_line = mapping_positions(observation)
    executable = {(item["corpus_id"], item["id"], tuple(item["source_lines"])) for item in observation["executable_rules"]}
    covered = set()
    owners = {}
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
            if status == "covered" and category == "templates":
                raise WorkspaceError("The whole function is the highest resource matching layer")
            require_reason(entry)
            selected = entry.get("id")
            scoped_template = None
            if category == "templates" and entry.get("region_id"):
                loop = next((loop for loop in observation.get("loop_candidates", [])
                             if loop["region_id"] == entry["region_id"]), None)
                scoped_template = next((asset for asset in (loop or {}).get("matched_templates", [])
                                        if asset["id"] == selected), None)
                if not scoped_template:
                    raise WorkspaceError("Bind the template to its reviewed complete loop")
            if status in {"use", "reference"} and selected not in matches and not scoped_template:
                raise WorkspaceError(f"{category}: resource has no matching inspection evidence: {selected}")
            if category == "templates" and status in {"use", "reference"}:
                template = scoped_template or next(item for item in observation["templates"]["candidates"] if item["id"] == selected)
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
                    if scoped_template:
                        if set(positions) != set(loop["source_lines"]):
                            raise WorkspaceError("Locate all source lines owned by the complete loop template")
                        evidence = scoped_template["contract_review"]
                    else:
                        evidence = template_review((semantics or {}).get("contract"), selected,
                                                   ("signature", "boundary", "effects"))
                    entry["contract_review"] = {"semantics": observation["semantics"], **evidence}
                if category == "blocks":
                    entry["contract_review"] = verify_block_contract(observation, reviewed, regions, entry, positions)
                claimed = lines if category == "templates" and not scoped_template else set(positions)
                if claimed & covered:
                    raise WorkspaceError("Executable resource applications overlap at the same source instruction")
                covered.update(claimed)
                owners.update((line, (category, selected)) for line in claimed)
                if category == "templates":
                    entry["covered_source_lines"] = sorted(claimed)
            if positions:
                entry["source_lines"] = positions
                entry["source_forms"] = source_forms(positions, observation)
    if not any(entry["status"] == "use" for entry in resources["templates"]):
        contract = (semantics or {}).get("contract")
        reviews = contract.get("templates", {}) if isinstance(contract, dict) else {}
        referenced = {entry.get("id") for entry in resources["templates"] if entry["status"] == "reference"}
        for template in observation["templates"]["candidates"]:
            if template["kind"] != "kernel" or template["id"] in referenced:
                continue
            review = reviews.get(template["id"]) if isinstance(reviews, dict) else None
            if isinstance(review, dict) and review.get("status") == "matched" and all(
                    is_text(review.get(name)) for name in ("signature", "boundary", "effects")):
                raise WorkspaceError("Record why this alternative does not adopt the confirmed whole-function template: "
                                     + template["id"])
    function["covered_lookups"] = later_layer_coverage(observation, function, owners, regions, reviewed, rules_by_line)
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


def workspace_word_constraint(workspace):
    # The stage-3 record can also contain unrelated migration decisions.
    path = workspace.path("reports/plan9_decisions.json")
    if not path.exists():
        return None
    record = read_json(path)
    if not isinstance(record, dict):
        raise WorkspaceError("Expected an object in reports/plan9_decisions.json")
    if "word" not in record:
        return None
    word = record["word"]
    if (record.get("stage") != 3 or not isinstance(word, dict) or type(word.get("allowed")) is not bool
            or word["allowed"] and not isinstance(word.get("scopes"), list)):
        raise WorkspaceError("Invalid explicit WORD constraint in reports/plan9_decisions.json")
    return word


def bind_word_constraint(workspace, plan, args):
    if "sve" not in plan["features"]:
        return
    constraint = workspace_word_constraint(workspace)
    if plan.get("word_constraint") != constraint:
        raise WorkspaceError("The explicit workspace WORD constraint changed; freeze a new resource plan")
    if constraint is not None:
        decisions = getattr(args, "decisions", None) or workspace.path("reports/plan9_decisions.json")
        record = read_json(decisions)
        if record.get("stage") != 3 or record.get("word") != constraint:
            raise WorkspaceError("Use the explicit WORD constraint frozen for this candidate")
        args.decisions = str(decisions)


def model_only_composition(regional, generation):
    """Both sealing and generation call this after validating any rejected template against the inspection."""
    return bool(regional and generation.get("mode") == "compose" and generation.get("blocks") == [] and
                (not regional.get("template_id") or generation.get("template_rejection")))


def freeze_plan(workspace, spec_path):
    from plan9_regional import check_plan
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
    planned_ids = {item["id"] for item in functions}
    expected_ids = {spec["regional_sve"]["function_id"]} if spec.get("regional_sve") else set(observed)
    if len(functions) != len(planned_ids) or planned_ids != expected_ids or not planned_ids <= set(observed):
        raise WorkspaceError("Plan and inspection cover different functions")
    for function in functions:
        item = observed[function["id"]]
        if item["facts"]:
            verify_ref(workspace, item["facts"])
        review = read_semantics(workspace, item["semantics"], item.get("context", {}))
        verify_dispositions(item, function, review)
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
    if any(entry.get("fixed_kernel_trial") and (mode != "candidate" or entry.get("region_id") != generation.get("region"))
           for function in functions for entry in function["resources"]["blocks"]):
        raise WorkspaceError("A generated standalone kernel binding cannot authorize embedding a block in another implementation")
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
    if task_plan.get("runtime_context"):
        if inspection.get("runtime_context") != task_plan["runtime_context"]:
            raise WorkspaceError("Refresh the inspection with the active target and model runtime")
        data["runtime_context"] = task_plan["runtime_context"]
    constraint = workspace_word_constraint(workspace)
    if constraint is not None:
        data["word_constraint"] = constraint
    from plan9_first_entry import check_writable_fixture, configure
    data.update(configure(workspace, task_plan, data, spec))
    check_writable_fixture(workspace, task_plan, data, observed)
    regional = check_plan(spec, functions, generation, observed)
    if generation.get("template_rejection") is not None:
        from plan9_auto_plan import verify_alternative
        verify_alternative(workspace, spec["inspection"], observed, regional, generation)
    if regional is not None and mode == "patch":
        raise WorkspaceError("Use compose and an SVE assembly source for a regional SVE plan")
    uses = planned_uses(data)
    template_ids = {entry[2] for entry in uses if entry[1] == "templates"}
    block_ids = [entry[2] for entry in uses if entry[1] == "blocks"]
    block_ids.extend(item["block_id"] for function in functions for item in function["resources"]["mappings"]
                     if item["status"] == "use")
    if mode == "instantiate":
        if template_ids != {generation["template_id"]} or block_ids or len(functions) != 1:
            raise WorkspaceError("Instantiation must match the selected whole function template")
    elif mode in {"compose", "candidate"}:
        empty_sve_composition = model_only_composition(regional, generation)
        if (template_ids or (not block_ids and not empty_sve_composition)
                or not isinstance(generation.get("blocks"), list)
                or Counter(generation["blocks"]) != Counter(block_ids)):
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
        if "template_id" in generation and generation["template_id"] != matching[0][1]["id"]:
            raise WorkspaceError("Generator template differs from the adopted regional template")
    if regional is not None:
        data["regional_sve"] = regional
    if generation.get("recipe") is not None:
        if mode != "compose":
            raise WorkspaceError("Only a composition accepts a prepared recipe")
        recipe = verify_ref(workspace, generation["recipe"])
        draft = read_json(recipe)
        if [slot["template_id"] for slot in draft["blocks"]] != generation["blocks"]:
            raise WorkspaceError("Prepared composition differs from the planned block sequence")
        data["recipe_inputs"] = [ref(workspace, recipe.parent / draft[role + "_source"]) for role in ("asm", "go")]
    destination = workspace.path(f"asm_graph/resource-plans/{spec['candidate_id']}/{revision}.json")
    if destination.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the sealed resource plan outside the candidate repository")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_json(destination, data)
    except FileExistsError:
        if read_json(destination) != data:
            raise WorkspaceError("This candidate revision already has a different plan; seal a new revision")
    return {"status": "planned", "resource_plan": ref(workspace, destination)}


def load_plan(workspace, path, *, current_catalog=False):
    plan = read_json(path)
    if (plan.get("schema_version") != 1 or plan.get("status") != "planned"
            or Path(plan["workspace"]).resolve() != workspace.root
            or path != workspace.path(f"asm_graph/resource-plans/{identifier(plan['candidate_id'])}/{plan['revision']}.json")):
        raise WorkspaceError("Use the sealed resource plan for this migration")
    inspection = read_json(verify_ref(workspace, plan["inspection"]))
    if current_catalog and inspection["catalog"] != catalog_identity():
        raise WorkspaceError("Resource catalog changed after inspection")
    if current_catalog or "regional_sve" in plan:
        from plan9_regional import check_plan

        recorded = plan.get("regional_sve")
        checked = check_plan(plan, plan["functions"], plan["generation"], {item["id"]: item for item in inspection["functions"]})
        if checked and recorded and not current_catalog and "isa" not in recorded and not recorded.get("scope"):
            checked.pop("isa", None)  # Old non-loop records predate the ISA field.
        if recorded != checked:
            raise WorkspaceError("Invalid sealed regional SVE identity")
    if plan["generation"].get("template_rejection") is not None:
        from plan9_auto_plan import verify_alternative
        verify_alternative(workspace, plan["inspection"], {item["id"]: item for item in inspection["functions"]},
                           plan["regional_sve"], plan["generation"])
    for item in inspection["functions"]:
        for key in ("facts", "semantics"):
            if item[key]:
                verify_ref(workspace, item[key])
    for item in plan["inputs"]:
        verify_ref(workspace, item)
    if recipe_ref := plan["generation"].get("recipe"):
        recipe = verify_ref(workspace, recipe_ref)
        draft = read_json(recipe)
        if [ref(workspace, recipe.parent / draft[role + "_source"]) for role in ("asm", "go")] != plan["recipe_inputs"]:
            raise WorkspaceError("Prepared composition sources changed after the candidate was sealed")
    task_plan, task, _ = task_context(workspace, plan["task_plan"], plan["task_id"])
    if (plan.get("runtime_context") != task_plan.get("runtime_context")
            or inspection.get("runtime_context") != task_plan.get("runtime_context")):
        raise WorkspaceError("Resource evidence belongs to a different target or model runtime")
    if (task_plan["base_commit"] != plan["base_commit"]
            or [*task["write_paths"]] != plan["write_paths"]
            or not {entry["id"] for entry in plan["functions"]} <= set(task["functions"])):
        raise WorkspaceError("Resource plan is no longer within the scheduled task")
    observed = {item["id"]: item for item in inspection["functions"]}
    for item in plan["functions"]:
        data = workspace.git_bytes("cat-file", "blob", f"{plan['parent_tree']}:{item['file']}")
        if digest(data) != item["source_sha256"]:
            raise WorkspaceError("Resource plan source identity changed")
        if current_catalog:
            snapshot = observed[item["id"]]
            review = read_semantics(workspace, snapshot["semantics"], snapshot["context"])
            checked = deepcopy(item)
            verify_dispositions(snapshot, checked, review)
            if checked != item:
                raise WorkspaceError("Sealed resource plan is missing or changes its checked contract evidence")
    from plan9_first_entry import check_writable_fixture, configure
    configure(workspace, task_plan, plan, plan, historical=True)
    check_writable_fixture(workspace, task_plan, plan, observed)
    return plan


def check_generation(path, mode, args, requested):
    from plan9_sve_execution import current_target_check
    from plan9_templates import hardware_features, sve_markers
    from plan9_tasks import require_active_plan

    path = Path(path).resolve()
    plan = read_json(path)
    workspace = Workspace(plan["workspace"], plan["repo"])
    plan = load_plan(workspace, workspace.path(path), current_catalog=True)
    require_active_plan(workspace, plan["task_plan"])
    from plan9_first_entry import require_current
    require_current(plan)
    generation = plan["generation"]
    modes = {generation["mode"]}
    # Only generate_candidate sets this digest after checking its CFG and region.
    if generation["mode"] == "candidate" and getattr(args, "expected_resource_plan_sha256", None):
        modes.add("compose")
    if mode not in modes or any(generation.get(key) != value for key, value in requested.items()):
        raise WorkspaceError("Generation arguments differ from the approved resource plan")
    if (plan.get("runtime_context") and plan.get("regional_sve") and generation["mode"] == "compose"
            and not generation.get("recipe")):
        source = next(f for f in plan["functions"] if f["id"] == plan["regional_sve"]["function_id"])
        original = asm_symbol_name(source["symbol"])
        planned = asm_symbol_name(plan["first_entry"]["implementation"]["symbol"])
        if (planned != generation["function"]
                or read_json(Path(args.recipe)).get("model_callable") != {"source_symbol": original}):
            raise WorkspaceError("Compose the model source under its sealed first-entry callable contract")
    if mode == "compose" and not requested["blocks"]:
        regional = plan.get("regional_sve")
        if not model_only_composition(regional, generation):
            raise WorkspaceError("A composition without blocks needs a sealed regional model route with no usable template")
    inspection = read_json(verify_ref(workspace, plan["inspection"]))
    sve_host = False
    if mode == "compose" and (plan.get("regional_sve") or {}).get("isa") != "sve":
        recipe = Path(args.recipe)
        sve_host = bool(sve_markers((recipe.parent / read_json(recipe)["asm_source"]).read_text(encoding="utf-8")))
    current_target_check(workspace, plan, inspection, sve_host=sve_host)
    if "regional_sve" in plan:
        from plan9_templates import assembler_context

        isa = plan["regional_sve"].get("isa", "sve")
        required = set(plan["regional_sve"].get("required_features", []))
        if isa == "sve":
            required.add("sve")
        elif isa == "neon":
            required.add("asimd")
        actual = hardware_features(getattr(args, "feature", None)) or []
        if not required.issubset(actual):
            raise WorkspaceError(f"Specify the verified target {isa.upper()} capabilities for regional generation")
        context, _, _, _ = assembler_context(args)
        fields = ("build_cwd", "asmflags", "goexperiment", "goarm64")
        if any(context[key] != plan["toolchain"][key] for key in fields):
            raise WorkspaceError("Use the inspected package and effective assembler settings for regional generation")
    if mode == "candidate":
        if generation.get("template_id") and generation["template_id"] != getattr(args, "template_id", None):
            raise WorkspaceError("Generation template differs from the approved regional template")
        if (generation["source_function"] != args.source_function or not plan["cfg"]
                or verify_ref(workspace, plan["cfg"]) != Path(args.cfg).resolve()):
            raise WorkspaceError("Candidate source and CFG differ from the approved resource plan")
        approved = {verify_ref(workspace, item["semantics"]) for item in inspection["functions"] if item["semantics"]}
        if getattr(args, "auto_region", False):
            snapshot = next(item for item in inspection["functions"] if item["id"] == args.source_function)
            expected = [item for item in (snapshot.get("automatic_regions") or {}).get("regions", [])
                        if item.get("kernel_match", {}).get("region_id") == args.region]
            if (not expected or args.automatic_region_proof not in expected
                    or Path(args.project_root).resolve() != workspace.repo):
                raise WorkspaceError("Automatic region proof differs from the frozen inspection")
        elif not args.regions or not {Path(item).resolve() for item in args.regions} <= approved:
            raise WorkspaceError("Candidate semantic inputs were not inspected")
    if mode == "compose" and generation.get("recipe") and Path(args.recipe).resolve() != verify_ref(workspace, generation["recipe"]):
        raise WorkspaceError("Composition must use the candidate's frozen recipe")
    if generation["function"] != args.function or generation["package"] != args.package:
        raise WorkspaceError("Generation target differs from the approved resource plan")
    if str(args.go_version).removeprefix("go") != str(plan["go_version"]).removeprefix("go"):
        raise WorkspaceError("Generation Go version differs from the approved resource plan")
    features = hardware_features(getattr(args, "feature", None)) or []
    bind_word_constraint(workspace, plan, args)
    if not set(features) <= set(hardware_features(plan["features"])):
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


GO_COMMENTS_AND_LITERALS = re.compile(
    r"""//[^\n]*|/\*.*?\*/|`[^`]*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""", re.S,
)


def go_declaration(content, symbol, *, external=False):
    """Locate a Go body or an explicitly requested public assembly declaration."""
    masked = GO_COMMENTS_AND_LITERALS.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), content)
    top_level = list(re.finditer(r"^(?:func|var|const|type|import|package)\b[^\S\n]*", masked, re.M))
    name = re.compile(r"func\s+(?:\(([^\n()]*)\)\s+)?([^\W\d]\w*)\s*(?=[\[(])")
    matches = []
    for index, declaration in enumerate(top_level):
        header = name.match(masked, declaration.start())
        if not header:
            continue
        receiver, method = header.groups()
        if receiver and "." in symbol:
            names = receiver.partition("[")[0].split()
            if not names:
                continue
            method = names[-1].lstrip("*") + "." + method
        if method == symbol:
            stop = top_level[index + 1].start() if index + 1 < len(top_level) else len(content)
            matches.append((header, stop))
    if len(matches) != 1:
        raise WorkspaceError(f"Go function missing or ambiguous: {symbol}")
    header, stop = matches[0]
    if external and (header[1] or not symbol[0].isupper() or re.search(
            r"(?m)^//go:linkname[ \t]+" + re.escape(symbol) + r"[ \t]+\S", content)):
        raise WorkspaceError("Direct assembly entries need a public Go declaration bound to its own symbol")
    level = 0
    body = False
    for token in re.finditer(r"\b(?:struct|interface)\s*\{|[(){}\[\]]", masked[header.end():stop]):
        value = token[0]
        if value.endswith(("{", "(", "[")):
            if level == 0:
                body = value == "{"
            level += 1
        else:
            level -= 1
            if level == 0 and body:
                if external:
                    raise WorkspaceError("The public Go declaration for a direct assembly entry must be bodyless")
                start = content.count("\n", 0, header.start()) + 1
                end = header.end() + token.end()
                last = content.find("\n", end)
                return start, content[header.start():last if last >= 0 else stop].splitlines()
    if external and level == 0:
        end = header.start() + len(masked[header.start():stop].rstrip())
        start = content.count("\n", 0, header.start()) + 1
        last = content.count("\n", 0, end) + 1
        return start, content.splitlines()[start - 1:last]
    raise WorkspaceError(f"Go declaration has no verified function body: {symbol}")


def go_body_has_code(text, target, entry):
    first, last = target["first_line"], target["last_line"]
    lines = text.splitlines()[first - 1:last]
    if first == entry["first_line"]:
        _, _, lines[0] = lines[0].partition("{")
    return any(line.split("//", 1)[0].strip(" \t{}") for line in lines)


def test_names(names):
    return (isinstance(names, list) and bool(names) and all(isinstance(name, str)
            and name.startswith("Test") for name in names) and len(names) == len(set(names)))


def check_names(checks, kind, tests, candidate=None):
    if not test_names(tests):
        return False
    selected = {name for check in checks if check["kind"] == kind
                and (check.get("candidate_id"), check.get("revision")) == (candidate or (None, None))
                for name in check["tests"]}
    return set(tests) <= selected


def verified_target(workspace, result, changes, target, *, model=False):
    if target["file"] not in changes:
        raise WorkspaceError("Locate the target in a changed file")
    blob = workspace.git_bytes("cat-file", "blob", f"{result}:{target['file']}")
    return blob, target_snippet(blob.decode("utf-8"), target, model=model)


def target_snippet(text, target, *, model=True):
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
    return snippet


def verify_used_resources(workspace, plan, plan_ref, use, result, manifest, *, verify_current_rules=True):
    from plan9_blocks import DEFAULT_BLOCKS, assembly_fragment, expand_block

    if use.get("plan_sha256") != plan_ref["sha256"] or use.get("result_tree") != result:
        raise WorkspaceError("Actual resource use must identify this plan and candidate result tree")
    changes = set(workspace.git("diff", "--name-only", "--no-renames", plan["parent_tree"], result, "--").splitlines())
    if not changes <= set(plan["write_paths"]):
        raise WorkspaceError("Candidate writes outside the scheduled task: " + ", ".join(sorted(changes - set(plan["write_paths"]))))
    generation = plan["generation"]
    if "regional_sve" in plan and verify_current_rules and plan["regional_sve"].get("isa") in {"scalar", "neon"}:
        if (not manifest or manifest.get("encoding") or manifest.get("go") != plan["toolchain"]
                or manifest.get("validation", {}).get("assembly") != "passed"):
            raise WorkspaceError("The scalar loop candidate needs assembly evidence from the inspected toolchain")
    elif "regional_sve" in plan and verify_current_rules:
        encoding = (manifest or {}).get("encoding") or {}
        probe = encoding.get("probe") or {}
        expected = {"word": "unsupported", "native": "supported"}.get(encoding.get("mode"))
        checked_context = ("binary_sha256", "assembler_sha256", "build_cwd", "asmflags", "goexperiment", "goarm64")
        if (not expected or probe.get("status") != expected or probe.get("control", {}).get("status") != "passed"
                or not probe.get("required_forms") or (manifest or {}).get("validation", {}).get("assembly") != "passed"
                or any(probe.get("go", {}).get(key) != plan["toolchain"][key] for key in checked_context)):
            raise WorkspaceError("Regional SVE requires actual probe and assembly evidence for the inspected build")
    if (plan.get("word_constraint") is not None and ((manifest or {}).get("encoding") or {}).get("mode") == "word"):
        constraint = plan["word_constraint"]
        scope = manifest.get("scope")
        if (constraint.get("allowed") is not True or not scope or scope not in constraint.get("scopes", [])
                or not (manifest.get("word_authorization") or {}).get("sha256")):
            raise WorkspaceError("Recorded WORD output conflicts with the frozen explicit constraint")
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
                           if item["status"] == "use" and item["id"] == key[2] and item.get("source_lines") == list(key[3]))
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

    verify_implementation_evidence(workspace, plan, use, result)


def verify_scheduled_generation(workspace, attempt, archive):
    provisional = read_json(verify_ref(workspace, attempt["manifest"]))
    formal = read_json(verify_ref(workspace, archive["generator"]["manifest"]))
    if attempt.get("resource_plan") and (attempt["resource_plan"] != archive["resources"]["plan"]
            or provisional.get("resource_plan") != formal.get("resource_plan")
            or attempt["candidate_id"] != archive["candidate_id"] or attempt["revision"] != archive["revision"]):
        raise WorkspaceError("Regional generation and actual use belong to different sealed candidate revisions")
    source_identity = "template_sha256" if archive["mode"] == "instantiate" else "composition_sha256"
    if not formal.get(source_identity) or formal[source_identity] != provisional.get(source_identity):
        raise WorkspaceError("Replay the template or composition generated for this scheduled region")


def generated_body(workspace, archive, plan):
    from plan9_first_entry import named_assembly_body

    manifest = read_json(verify_ref(workspace, archive["generator"]["manifest"]))
    artifacts = [(name, record) for name, record in archive["generator"]["outputs"].items() if name.endswith("_arm64.s")]
    if len(artifacts) != 1:
        raise WorkspaceError("Identify the archived generator's ARM64 assembly output")
    name, artifact = artifacts[0]
    if artifact["sha256"] != manifest["outputs"].get(name):
        raise WorkspaceError("The archived assembly differs from its generator manifest")
    code = verify_ref(workspace, artifact).read_text()
    symbols = TEXT.findall(code)
    # A guarded region generator names the Go dispatcher and its assembly kernel separately.
    symbol = symbols[0] if len(symbols) == 1 else "·" + plan["generation"]["function"]
    return named_assembly_body(code, symbol)


def verify_loop_generation(workspace, attempt, archive, plan):
    """The measured entry must execute the loop built from the scheduled model/template output."""
    from plan9_first_entry import assembly_body

    verify_scheduled_generation(workspace, attempt, archive)
    if assembly_body(workspace, archive["result_tree"], plan["first_entry"]["implementation"]) != generated_body(
            workspace, archive, plan):
        raise WorkspaceError("The integrated complete-loop kernel differs from the generated assembly")


def reachable_arm64_lines(body):
    """Follow fall-throughs and explicit local branches when locating an integrated fragment."""
    labels, opcodes = {}, {}
    for i, line in enumerate(body):
        match = re.match(r"^([.\w]+):(?:\s*(.*))?$", line)
        if match:
            labels[match[1]] = i
            line = match[2] or ""
        fields = line.split(None, 1)
        opcodes[i] = (fields[0] if fields else "", fields[1] if len(fields) > 1 else "")
    jumps = {"B", "BR", "JMP", "BEQ", "BNE", "BCS", "BCC", "BHS", "BLO", "BMI", "BPL", "BVS", "BVC",
             "BHI", "BLS", "BGE", "BLT", "BGT", "BLE", "CBZ", "CBZW", "CBNZ", "CBNZW", "TBZ", "TBNZ"}
    seen, work = set(), [1]
    while work:
        i = work.pop()
        if i in seen or i >= len(body):
            continue
        seen.add(i)
        op, args = opcodes[i]
        target = args.rsplit(",", 1)[-1].strip()
        if op in jumps and target in labels:
            work.append(labels[target])
        if op not in {"B", "BR", "JMP", "RET", "RETAA", "RETAB", "ERET", "UNDEF", "HLT", "BRK"}:
            work.append(i + 1)
    return seen


def verify_regional_generation(workspace, attempt, archive, plan, use):
    """Check the scheduled kernel in the named implementation exercised by the real Go entry."""
    from plan9_blocks import assembly_fragment
    from plan9_first_entry import same_target, assembly_body

    verify_scheduled_generation(workspace, attempt, archive)
    expected = generated_body(workspace, archive, plan)
    tree, target = archive["result_tree"], plan["first_entry"]["implementation"]
    body = assembly_body(workspace, tree, target)
    def location(target, first=None, last=None):
        content = workspace.git_bytes("cat-file", "blob", f"{tree}:{target['file']}").decode()
        start, lines = symbol_text(content, target["symbol"])
        return {"file": target["file"], "symbol": target["symbol"],
                "first_line": first or start, "last_line": last or start + len(lines) - 1}

    if body == expected:
        return location(target)
    live = reachable_arm64_lines(body)
    canonical = assembly_fragment("\n".join(body)).splitlines()
    generated = assembly_fragment("\n".join(expected)).splitlines()
    if len(generated) > 1 and canonical[0] == generated[0]:
        content = workspace.git_bytes("cat-file", "blob", f"{tree}:{target['file']}").decode()
        start, lines = symbol_text(content, target["symbol"])
        numbers = [n for n, line in enumerate(lines, start) if line.split("//", 1)[0].strip()]
        for i in sorted(live):
            if canonical[i:i + len(generated) - 1] == generated[1:]:
                return location(target, numbers[i], numbers[i + len(generated) - 2])

    region = plan["regional_sve"]
    placements = [item for key in ("uses", "model_gaps", "retained") for item in use.get(key, [])
                  if item["function_id"] == region["function_id"] and item.get("target")]
    # A direct Go declaration can branch to the original kernel under another local symbol.
    transfer = re.compile(r"(?:BL|CALL|B|JMP)\s+·([^\s()]+)\(SB\)")
    calls = {asm_symbol_name(match[1]) for i in live if (match := transfer.fullmatch(body[i]))}
    for item in placements:
        child = item["target"]
        if (child["file"].endswith(".s") and Path(child["file"]).parent == Path(target["file"]).parent
                and asm_symbol_name(child["symbol"]) in calls and assembly_body(workspace, tree, child) == expected):
            return location(child)
    # verify_used_resources has already checked the slot's operands and bytes in this exact tree.
    # Only a template bound to this region can be inlined; surrounding model code needs the body proof above.
    function = next(item for item in plan["functions"] if item["id"] == region["function_id"])
    selected = {tuple(item["source_lines"]) for item in function["resources"]["blocks"]
                if item["status"] == "use" and item["id"] == region.get("template_id")
                and item.get("region_id") == region["region_id"]}
    slots = [item["target"] for item in placements if item.get("category") == "blocks"
             and item["id"] == region.get("template_id") and tuple(item["source_lines"]) in selected
             and same_target(item["target"], target)]
    if slots and attempt["commands"][0]["name"] == "generate":
        source = workspace.git_bytes("cat-file", "blob", f"{tree}:{target['file']}").decode()
        start, lines = symbol_text(source, target["symbol"])
        numbers = [i for i, line in enumerate(lines, start) if line.split("//", 1)[0].strip()]
        for slot in slots:
            indices = [i for i, number in enumerate(numbers) if slot["first_line"] <= number <= slot["last_line"]]
            if indices and indices[0] in live:
                return location(target, slot["first_line"], slot["last_line"])
    raise WorkspaceError("The exercised assembly must contain the generated regional kernel or its verified reachable template slot")


def verify_implementation_evidence(workspace, plan, use, result):
    functions = {item["id"]: item for item in plan["functions"]}
    seen = set()
    for item in use.get("entries", []):
        function = item["function_id"]
        target = item["target"]
        if function not in functions or function in seen or not go_implementation(target):
            raise WorkspaceError("Each Go entry must identify one planned source function")
        if not all(test_names(item.get(kind)) for kind in ("differential_tests", "dispatch_tests")):
            raise WorkspaceError("A Go entry requires named differential and dispatch tests")
        blob, _ = verified_target(workspace, result, {target["file"]}, target)
        direct = target.get("kind") == "assembly_declaration"
        if direct:
            first = plan.get("first_entry", {})
            if (first.get("kind") != "assembly_declaration"
                    or (first["file"], first["symbol"]) != (target["file"], target["symbol"])):
                raise WorkspaceError("Bind the direct Go declaration to its exercised assembly entry")
        start, body = go_declaration(blob.decode("utf-8"), target["symbol"], external=direct)
        if target["first_line"] != start or target["last_line"] != start + len(body) - 1:
            raise WorkspaceError("Record the complete Go entry declaration and body")
        seen.add(function)
    seen.clear()
    for item in use.get("retained", []):
        function, index = item["function_id"], item["index"]
        if (function not in functions or type(index) is not int
                or not 0 <= index < len(functions[function].get("retained", [])) or (function, index) in seen):
            raise WorkspaceError("Retained implementation must identify one planned retained range")
        target = item["target"]
        verified_target(workspace, result, {target["file"]}, target)
        seen.add((function, index))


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
    from plan9_first_entry import require_current
    require_current(plan)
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
    for item in use.get("entries", []):
        if not set(item["differential_tests"]) <= set(spec["differential_tests"]):
            raise WorkspaceError("Go entry differential tests must be archived with the candidate")
    evidence = {"plan": plan_ref, "use": use_ref}
    if plan.get("regional_sve") and read_json(verify_ref(workspace, plan["task_plan"])).get("sve_execution_version"):
        from plan9_sve_execution import execute_plan, read_attempt
        job = execute_plan(workspace, plan_ref, execute=False)
        attempt = read_attempt(workspace, job["receipt"])
        if job["status"] != "generated" or manifest != read_json(verify_ref(workspace, attempt["manifest"])):
            raise WorkspaceError("Archive the generator manifest from this sealed regional attempt")
        evidence["generation_attempt"] = job["receipt"]
    from plan9_first_entry import check_placement, validate
    check_placement(workspace, plan, use, spec["result_tree"])
    if "first_entry" in plan:
        validate(workspace, plan, plan_ref, spec.get("first_entry_receipt"), spec["result_tree"])
        evidence["first_entry_receipt"] = spec["first_entry_receipt"]
    return evidence


def verify_archive(workspace, archive, *, current=False):
    evidence = archive.get("resources")
    if not evidence:
        raise WorkspaceError("Selected candidate has no checked resource plan and actual application record")
    plan_ref = evidence["plan"]
    plan = load_plan(workspace, verify_ref(workspace, plan_ref), current_catalog=current)
    use = read_json(verify_ref(workspace, evidence["use"]))
    if any(archive[key] != plan[key] for key in ("candidate_id", "revision", "parent_tree", "base_commit")):
        raise WorkspaceError("Archived resource plan belongs to a different candidate revision")
    from plan9_first_entry import check_placement, validate
    check_placement(workspace, plan, use, archive["result_tree"])
    if "first_entry" in plan:
        validate(workspace, plan, plan_ref, evidence.get("first_entry_receipt"), archive["result_tree"], archive["toolchain"])
    manifest = read_json(verify_ref(workspace, archive["generator"]["manifest"])) if "generator" in archive else None
    if evidence.get("generation_attempt"):
        from plan9_sve_execution import read_attempt
        attempt = read_attempt(workspace, evidence["generation_attempt"])
        if attempt.get("resource_plan") != plan_ref or manifest != read_json(verify_ref(workspace, attempt["manifest"])):
            raise WorkspaceError("Archived actual use and generation attempt belong to different revisions")
    verify_used_resources(workspace, plan, plan_ref, use, archive["result_tree"], manifest, verify_current_rules=current)
    for item in use.get("entries", []):
        if not set(item["differential_tests"]) <= set(archive["differential_tests"]):
            raise WorkspaceError("Archived Go entry omits its differential tests")
    return plan


def assembly_placements(row):
    """Relate each implemented source range to its archived output location."""
    templates = {entry["id"]: entry["covered_source_lines"] for entry in row["resources"]["templates"]
                 if entry["status"] == "use"}
    for item in row["actual_use"]:
        lines = templates[item["id"]] if item["category"] == "templates" else item["source_lines"]
        yield lines, item["target"]
    for item in row["model_work"]:
        yield row["planned_gaps"][item["index"]]["source_lines"], item.get("target")


def executable_opcodes(instructions):
    opcodes = {line: code.split()[0] for line, code in instructions.items()}
    return {line: opcode for line, opcode in opcodes.items() if opcode not in ASSEMBLY_METADATA}


def source_opcodes(workspace, task_plan, sources):
    from plan9_region_scope import function_scope

    cfg_ref = task_plan.get("cfg")
    graph = read_json(verify_ref(workspace, cfg_ref)) if cfg_ref else {}
    graph_functions = {item["id"]: item for item in graph.get("functions", [])}
    graph_digests = graph.get("source_sha256", {})
    diagnostics = defaultdict(list)
    for item in graph.get("diagnostics") or []:
        diagnostics[item.get("file")].append(item)
    files = {}
    for identifier, source in sorted(sources.items()):
        path, symbol = source["file"], source["symbol"]
        if path not in files:
            files[path] = workspace.git_bytes("cat-file", "blob", f"{task_plan['base_commit']}:{path}").decode("utf-8")
        instructions = source_instructions(files[path], symbol)
        if identifier in graph_functions and graph_digests.get(path) == source.get("source_sha256"):
            instructions = scoped_instructions(instructions, function_scope(graph_functions[identifier], diagnostics[path]))
        yield identifier, source["symbol"], executable_opcodes(instructions)


def asm_symbol_name(symbol):
    return symbol.removesuffix("(SB)").removesuffix("<ABI0>").lstrip("·")


def go_implementation(target):
    path = target["file"]
    return (path.endswith(".go") and not path.endswith(("_amd64.go", "_test.go"))
            and target.get("kind") != "data")


def final_target(original, final, target):
    """Keep exact evidence in its original scope, allowing unique line shifts."""
    expected = target_snippet(original, target)
    if target["file"].endswith(".go") and target.get("symbol"):
        start, lines = go_declaration(original, target["symbol"], external=target.get("kind") == "assembly_declaration")
        if not start <= target["first_line"] <= target["last_line"] < start + len(lines):
            raise WorkspaceError("Original range is outside the Go declaration")
    if original == final:
        return target
    if target.get("kind") == "assembly_declaration":
        def build_header(text):
            return re.findall(r"(?m)^[ \t]*(?://(?:go:build|[ \t]*\+build)\b[^\n]*|package[ \t]+\w+)", text)
        if build_header(original) != build_header(final):
            raise WorkspaceError("The verified direct declaration changed package or build constraints")
    if target["file"].endswith(".go") and target.get("symbol"):
        start, lines = go_declaration(final, target["symbol"], external=target.get("kind") == "assembly_declaration")
    elif target["file"].endswith(".s") and target.get("kind") != "data":
        start, lines = symbol_text(final, target["symbol"])
    elif target["file"].endswith(".s") and target.get("symbol"):
        # The archived data snippet already identifies the DATA/GLOBL symbol.
        start, lines = 1, final.splitlines()
    else:
        # Without a declaration to anchor it, use the original position only.
        target_snippet(final, target)
        return target
    needle = expected.split("\n")
    matches = [start + i for i, line in enumerate(lines) if line == needle[0]
               and lines[i:i + len(needle)] == needle]
    if len(matches) != 1:
        raise WorkspaceError("The archived range is missing or ambiguous in its final symbol")
    return {**target, "first_line": matches[0], "last_line": matches[0] + len(needle) - 1}


def placement_records(row):
    for lines, target in assembly_placements(row):
        yield lines, target, "implementation" if lines else "integration"
    retained = {item["index"]: item["target"] for item in row.get("retained_work", [])}
    for index, item in enumerate(row.get("retained", [])):
        yield item["source_lines"], retained.get(index), "retained"


def assembly_target_paths(rows, dispositions=()):
    targets = [target for row in rows if row["status"] == "selected"
               for _, target, _ in placement_records(row)]
    targets.extend(item.get("target") for item in dispositions if item["status"] == "retained")
    return {target["file"] for target in targets if assembly_source(target)}


def implementation_coverage(workspace, task_plan, scope, rows, result_tree, checks=(), dispositions=(),
                            *, selected_files=None):
    if result_tree is None:
        raise WorkspaceError("Implementation coverage requires the final result tree")
    sources = {item["id"]: item for item in task_plan["functions"] if item["id"] in scope}
    if selected_files is None:
        selected_files = set(planned_assembly_selection(workspace, task_plan, result_tree,
                                                       assembly_target_paths(rows, dispositions))["selected"])
    by_function = defaultdict(list)
    for row in rows:
        if row["status"] == "selected":
            by_function[row["function_id"]].append(row)
    retained = {item["function_id"]: item for item in dispositions if item["status"] == "retained"}

    retained_scope = {(item["path"], asm_symbol_name(item["symbol"])) for check in checks
                      if check["kind"] == "coverage" and not ({"candidate_id", "revision"} & check.keys())
                      for item in check.get("scope", [])}
    blobs = {}

    def file_text(tree, path):
        key = (tree, path)
        if key not in blobs:
            try:
                blobs[key] = workspace.git_bytes("cat-file", "blob", f"{tree}:{path}").decode("utf-8")
            except (WorkspaceError, UnicodeDecodeError):
                blobs[key] = None
        if blobs[key] is None:
            raise WorkspaceError(f"Unable to read source at {tree}:{path}")
        return blobs[key]

    report = []
    for function, symbol, code in source_opcodes(workspace, task_plan, sources):
        issues, targets = [], []
        covered = set()
        has_body = False

        def resolve(tree, target, lines, role, candidate=(None, None)):
            identity = {"candidate_id": candidate[0], "revision": candidate[1],
                        "source_lines": sorted(lines), "role": role}
            try:
                path = target["file"]
                placed = final_target(file_text(tree, path), file_text(result_tree, path), target)
            except (WorkspaceError, KeyError, TypeError):
                issues.append({**identity, "code": "target_not_in_final_tree", "target": target})
                return None
            position = {"archived_target": target} if placed != target else {}
            targets.append({**identity, "target": placed, **position})
            return placed

        for row in by_function[function]:
            tree = row["result_tree"]
            candidate = row["candidate_id"], row["revision"]
            entry = None
            for item in row.get("entries", []):
                placed = resolve(tree, item["target"], [], "entry", candidate)
                if (placed and go_implementation(placed)
                        and check_names(checks, "differential", item.get("differential_tests"), candidate)
                        and check_names(checks, "dispatch", item.get("dispatch_tests"), candidate)):
                    entry = placed
                else:
                    issues.append({"code": "unverified_entry", "candidate_id": candidate[0],
                                   "revision": candidate[1]})
            placements = list(placement_records(row))
            if entry is None and any(target and go_implementation(target)
                                     for _, target, _ in placements):
                issues.append({"code": "missing_entry", "candidate_id": candidate[0], "revision": candidate[1]})
            for lines, target, role in placements:
                if not target:
                    if lines:
                        issues.append({"code": "missing_target", "candidate_id": candidate[0],
                                       "revision": candidate[1], "source_lines": sorted(lines)})
                    continue
                placed = resolve(tree, target, lines, role, candidate)
                if not lines or placed is None:
                    continue
                if assembly_source(placed) and placed["file"] in selected_files:
                    ops = executable_opcodes(source_instructions(file_text(result_tree, placed["file"]), placed["symbol"]))
                    if any(placed["first_line"] <= line <= placed["last_line"] for line in ops):
                        covered.update(lines)
                        has_body |= bool(set(ops.values()) - FORWARDING_OPS)
                elif go_implementation(placed):
                    if (entry and entry.get("kind") != "assembly_declaration"
                            and (placed["file"], placed.get("symbol")) == (entry["file"], entry["symbol"])
                            and entry["first_line"] <= placed["first_line"] <= placed["last_line"] <= entry["last_line"]
                            and go_body_has_code(file_text(result_tree, placed["file"]), placed, entry)):
                        covered.update(lines)
                        has_body = True
        if function in retained:
            item = retained[function]
            proof = item.get("target")
            if proof and check_names(checks, "fallback", item.get("fallback_tests")):
                placed = resolve(result_tree, proof, code, "retained")
                if assembly_source(placed) and placed["file"] in selected_files:
                    location = placed["file"], asm_symbol_name(placed["symbol"])
                    if location in retained_scope:
                        ops = executable_opcodes(source_instructions(file_text(result_tree, placed["file"]), placed["symbol"]))
                        if any(placed["first_line"] <= line <= placed["last_line"] for line in ops):
                            covered.update(code)
                            has_body = bool(set(ops.values()) - FORWARDING_OPS)
                    else:
                        issues.append({"code": "missing_retained_coverage", "target": placed})
                elif placed and go_implementation(placed) and placed.get("symbol"):
                    text = file_text(result_tree, placed["file"])
                    start, body = go_declaration(text, placed["symbol"])
                    entry = {"first_line": start, "last_line": start + len(body) - 1}
                    if go_body_has_code(text, placed, entry):
                        covered.update(code)
                        has_body = True
            else:
                issues.append({"code": "missing_fallback_evidence"})
        missing = sorted(set(code) - covered)
        substantive = bool(set(code.values()) - FORWARDING_OPS)
        if not missing and (not (covered & code.keys()) or (substantive and not has_body)):
            issues.append({"code": "missing_implementation_body"})
        report.append({"function_id": function, "symbol": symbol,
                       "status": "partial" if missing or issues else "complete",
                       "source_instruction_count": len(code), "uncovered_source_lines": missing,
                       "issues": issues, "targets": targets})
    return report


def full_assembly_report(workspace, task_plan, scope, rows, result_tree, *, coverage=None, selected_files=None):
    """Account for source instructions with live ARM64 assembly in the release tree."""
    if result_tree is None:
        raise WorkspaceError("Full assembly coverage requires the final result tree")
    sources = {item["id"]: item for item in task_plan["functions"]
               if item["id"] in scope and item["goarch"] == "amd64"}
    if selected_files is None:
        selected_files = set(planned_assembly_selection(workspace, task_plan, result_tree,
                                                       assembly_target_paths(rows))["selected"])
    implemented = {identifier: set() for identifier in sources}
    targets = {identifier: set() for identifier in sources}
    has_body = set()
    checked = {}
    for row in rows:
        identifier = row["function_id"]
        if row["status"] != "selected" or identifier not in sources:
            continue
        placements = assembly_placements(row)
        if coverage is not None:
            placements = ((item["source_lines"], item["target"]) for item in coverage[identifier]
                          if (item["candidate_id"], item["revision"]) == (row["candidate_id"], row["revision"]))
        for lines, target in placements:
            if not lines or not assembly_source(target) or target["file"] not in selected_files:
                continue
            path, symbol = target["file"], target["symbol"]
            location = path, symbol, target["first_line"], target["last_line"], target["sha256"]
            if location not in checked:
                try:
                    blob, _ = verified_target(workspace, result_tree, {path}, target)
                    code = executable_opcodes(source_instructions(blob.decode("utf-8"), symbol))
                    has_placement = any(target["first_line"] <= line <= target["last_line"] for line in code)
                    checked[location] = has_placement, bool(set(code.values()) - FORWARDING_OPS)
                except (WorkspaceError, UnicodeDecodeError):
                    checked[location] = False, False
            has_placement, substantive = checked[location]
            if has_placement:
                implemented[identifier].update(lines)
                targets[identifier].add((path, symbol))
                if substantive:
                    has_body.add(identifier)

    report = []
    for identifier, symbol, code in source_opcodes(workspace, task_plan, sources):
        lines = set(code)
        missing = sorted(lines - implemented[identifier])
        complete_body = identifier in has_body or not (set(code.values()) - FORWARDING_OPS)
        complete = bool(targets[identifier]) and not missing and complete_body
        report.append({"function_id": identifier, "symbol": symbol,
                       "status": "complete" if complete else "partial",
                       "source_instruction_count": len(lines), "uncovered_source_lines": missing,
                       "forwarding_only": bool(targets[identifier]) and not complete_body,
                       "targets": [{"file": name, "symbol": target} for name, target in sorted(targets[identifier])]})
    return report


def delivery_resources(workspace, selection, archives, *, required=False, active=None, result_tree=None):
    """Reconcile planned and actually integrated resources for the release tree."""
    from plan9_regional import delivery_review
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
    regional_rows = {}
    for pair, archive in archives.items():
        plan = verify_archive(workspace, archive, current=True)
        if task_plan.get("first_entry_version") and "first_entry" not in plan and "promotion_from" not in plan:
            raise WorkspaceError("Requalify the legacy candidate with a first-entry trial before selecting it")
        entry, _ = archived_plans[pair]
        if archive["resources"]["plan"] != ref(workspace, entry):
            raise WorkspaceError("Selected candidate is missing from the frozen migration plans")
        if task_plan.get("runtime_context"):
            from plan9_public_dispatch import require
            require(workspace, selection.get("production_dispatch"), archive["resources"]["plan"], result_tree, plan)
        applied.update(item["id"] for item in plan["functions"])
    history = defaultdict(list)
    from plan9_sve_execution import read_attempt
    for path in sorted(workspace.path("asm_graph/sve-execution").glob("*/jobs/*/attempt-*/receipt.json"),
                       key=lambda path: (path.stat().st_mtime_ns, path.name)):
        receipt = ref(workspace, path)
        job = read_json(path)
        if job.get("resource_plan") and job.get("task_plan") in lineage:
            attempt = read_attempt(workspace, receipt)
            history[attempt["resource_plan"]["sha256"]].append({"receipt": receipt, "status": attempt["status"],
                                                                  "error": attempt.get("error")})
    for pair, (entry, plan) in sorted(archived_plans.items()):
        archive = archives.get(pair)
        historic = workspace.path(f"reports/plan9-candidates/{pair[0]}/{pair[1]}/replay.json")
        prior = archive or (read_json(historic) if historic.is_file() else None)
        actual = None
        if prior and ((prior.get("resources") or {}).get("plan") != ref(workspace, entry)
                      or any(prior[field] != plan[field] for field in ("candidate_id", "revision", "base_commit",
                                                                      "parent_tree"))):
            raise WorkspaceError(f"Archived candidate receipt does not correspond to resource plan {pair}")
        measured_sve = not archive and bool(plan.get("regional_sve")) and excluded[pair]["status"] == "tested_not_selected"
        if (archive or measured_sve) and plan["task_plan"] != task_plan_ref:
            old = read_json(verify_ref(workspace, plan["task_plan"]))
            task_id = plan["task_id"]
            if task_contract(workspace, old, task_id) != task_contract(workspace, task_plan, task_id):
                raise WorkspaceError(f"Active plan changes the contract of selected or measured candidate {pair}")
        if prior and (prior.get("resources") or {}).get("use"):
            if not archive:
                verify_archive(workspace, prior, current=measured_sve)
            from plan9_entry_use import bind_use
            used = bind_use(workspace, prior["resources"], prior["result_tree"], prior["differential_tests"],
                            prior.get("toolchain"))
            actual = read_json(verify_ref(workspace, used["use"]))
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
                         "generation_attempt": (prior.get("resources") or {}).get("generation_attempt") if prior else None,
                         "generation_history": history[ref(workspace, entry)["sha256"]],
                         "resources": function["resources"], "planned_gaps": function["model_gaps"],
                         "retained": function.get("retained", []), "covered_lookups": function.get("covered_lookups", []),
                         "actual_use": use, "model_work": model,
                         "result_tree": prior["result_tree"] if archive else None,
                         "entries": [item for item in (actual or {}).get("entries", [])
                                     if item["function_id"] == function["id"]],
                         "retained_work": [item for item in (actual or {}).get("retained", [])
                                           if item["function_id"] == function["id"]]})
            if (plan.get("regional_sve") or {}).get("function_id") == function["id"]:
                rows[-1]["regional_sve"] = plan["regional_sve"]
                regional_rows[pair] = (plan, prior, rows[-1], disposition)
    scope = {function for task in task_plan["tasks"] for function in task["functions"]}
    if (applied & dispositions.keys() or not dispositions.keys() <= scope
            or scope - applied - dispositions.keys()):
        raise WorkspaceError("Account for all scheduled source functions in the selected candidates or function dispositions")
    incomplete = (any(item["status"] != "retained" for item in dispositions.values())
                  or any(item["status"] == "unverified" for pair, item in excluded.items()
                         if pair not in regional_rows or not task_plan.get("regional_review_version")))
    considered = assembly_target_paths(rows, dispositions.values())
    assembly_selection = planned_assembly_selection(workspace, task_plan, result_tree, considered)
    selected_files = set(assembly_selection["selected"])
    functions = implementation_coverage(workspace, task_plan, scope, rows, result_tree,
                                        selection.get("required_checks", []), dispositions.values(), selected_files=selected_files)
    incomplete = incomplete or any(item["status"] != "complete" for item in functions)
    report = {"task_plan": task_plan_ref, "candidates": rows, "function_dispositions": list(dispositions.values()),
              "implementation_coverage": functions}
    if task_plan.get("runtime_context") and archives:
        report["production_dispatch"] = selection["production_dispatch"]
    if considered:
        report["arm64_assembly_selection"] = assembly_selection
    has_sve_history = (regional_rows or any(source.get("sve_regions") for source in task_plan["functions"])
                       or workspace.path(f"asm_graph/sve-regions/{task_plan['base_commit']}").is_dir())
    if task_plan.get("regional_review_version") or selection.get("vector_reviews") or has_sve_history:
        regional = delivery_review(workspace, selection, task_plan_ref, task_plan, lineage, scope,
                                   regional_rows, functions)
        report["regional_sve"] = regional
        incomplete = incomplete or any("next_stage" in item for item in regional)
    if task_plan.get("full_assembly"):
        placements = {item["function_id"]: item["targets"] for item in functions}
        assembly = full_assembly_report(workspace, task_plan, scope, rows, result_tree, coverage=placements,
                                        selected_files=selected_files)
        report["assembly_coverage"] = assembly
        incomplete = incomplete or any(item["status"] != "complete" for item in assembly)
    return {**report, "completion": "partial" if incomplete else "complete"}


def render_summary(report):
    """Render the resource section verbatim from checked delivery evidence."""
    lines = ["## 八、逐函数资源使用与候选历史", ""]
    if report.get("completion") == "partial":
        lines.extend(["本轮迁移仍有验证或交付缺口。以下列出拟交付范围和候选核对结果，实际交付状态见验证记录。", ""])
    if report.get("stage4_entries"):
        lines.extend(["### 阶段 4 业务入口与区域生成记录", ""])
        for row in report["stage4_entries"]:
            entry = row["business_entry"]
            lines.append(f"- `{entry['entry']}`（`{entry['file']}` 的 `{entry['symbol']}`） · "
                         f"`{row['function_id']}` · {row.get('region_id') or '函数'}"
                         + (f" · ISA `{row['isa']}`" if row.get("isa") else ""))
            if row.get("route") == "pure_go":
                lines.append(f"  - 纯 Go 回退 · 阶段 3 决定 `{row['fallback_decision']}` · "
                             f"业务入口差分与路径证据 `{row['first_entry_receipt']['path']}`")
            for candidate in row.get("verified_candidates", []):
                lines.append(f"  - 阶段 4 首例 · {candidate['candidate_id']} / {candidate['revision']} · "
                             f"结果树 `{candidate['result_tree']}` · `{candidate['first_entry_receipt']['path']}`")
            if row.get("attempt"):
                lines.append(f"  - 区域生成回执 `{row['attempt']['path']}`")
            if row.get("satisfied_regions"):
                lines.append("  - 同一模板覆盖的区域 · " + "、".join(row["satisfied_regions"]))
            if row.get("model_request"):
                lines.append(f"  - 模型补写请求 `{row['model_request']['path']}` · SHA-256 `{row['model_request']['sha256']}`")
            if row.get("sve_specialist"):
                lines.append(f"  - 阶段 4.1 SVE 子 Skill · `{row['sve_specialist']['path']}` · "
                             f"SHA-256 `{row['sve_specialist']['sha256']}`")
            if row.get("sve_guidance"):
                ids = "、".join(item["id"] for item in row["sve_guidance"]["items"])
                lines.append(f"  - 请求中参考的 SVE 写法 · {ids}")
        lines.append("")
    if "regional_sve" in report:
        statuses = {"reviewed": "已复查", "review_missing": "待复查", "not_generated": "未生成",
                    "generation_failed": "生成失败", "unmeasured": "未测量", "unverified": "待接入或验证",
                    "tested_not_selected": "已测未采用", "not_applicable": "不适用",
                    "selected": "已选入提案", "withdrawn": "已撤回"}
        lines.extend(["### 整函数与局部 ISA 候选对账", ""])
        for item in report["regional_sve"]:
            location = f"`{item['function_id']}`"
            if item.get("isa"):
                location += f" · {item['isa'].upper()}"
            if item.get("region_id"):
                location += f" · 区域 `{item['region_id']}`"
            if item.get("entry"):
                location += f" · 入口 `{item['entry']}`"
            if item.get("candidate_id"):
                location += f" · {item['candidate_id']} / {item['revision']}"
            evidence = f" · `{item['evidence']['path']}`" if item.get("evidence") else ""
            reason = f" · {item['reason']}" if item.get("reason") else ""
            next_stage = f" · 返回阶段 {item['next_stage']}" if "next_stage" in item else ""
            lines.append(f"- {location} · {statuses[item['status']]}{reason}{evidence}{next_stage}")
        lines.append("")
    final_locations = {}
    if "implementation_coverage" in report:
        labels = {
            "target_not_in_final_tree": "最终树缺少原落点，或存在多处匹配",
            "missing_target": "源范围缺少实现落点",
            "unverified_entry": "Go 入口缺少有效落点、差分或分发检查",
            "missing_entry": "Go 实现范围未绑定有效入口",
            "missing_fallback_evidence": "保留实现缺少落点或回退检查",
            "missing_retained_coverage": "保留汇编缺少覆盖检查",
            "missing_implementation_body": "缺少实际实现主体",
        }
        lines.extend(["### 最终交付树逐函数对账", "",
                      "以下为源码结构和验证计划对账，阶段 5 实际执行结果见验收记录。", ""])
        for item in report["implementation_coverage"]:
            missing = ", ".join(map(str, item["uncovered_source_lines"])) or "无"
            lines.append(f"- `{item['function_id']}` · {item['status']} · 未覆盖源行 {missing}")
            for placement in item["targets"]:
                target = placement["target"]
                archived = placement.get("archived_target", target)
                final_locations[(item["function_id"], placement["candidate_id"], placement["revision"],
                                 digest(json.dumps(archived, sort_keys=True).encode()))] = target
                source = ", ".join(map(str, placement["source_lines"])) or "无"
                candidate = (f" · {placement['candidate_id']} / {placement['revision']}"
                             if placement["candidate_id"] else "")
                location = f"`{target['file']}` {target.get('symbol', '')}".rstrip()
                shift = f" · 原位置第 {archived['first_line']}–{archived['last_line']} 行" if archived != target else ""
                lines.append(f"  - {placement['role']}{candidate} · 源行 {source} · {location} "
                             f"第 {target['first_line']}–{target['last_line']} 行{shift}")
            for issue in item["issues"]:
                subject = issue.get("target", {}).get("file")
                candidate = (f" · {issue['candidate_id']} / {issue['revision']}"
                             if issue.get("candidate_id") else "")
                lines.append(f"  - {labels.get(issue['code'], issue['code'])}{candidate}"
                             + (f" · `{subject}`" if subject else ""))
        lines.append("")
    if "assembly_coverage" in report:
        lines.extend(["### ARM64 汇编实现对账", ""])
        for item in report["assembly_coverage"]:
            missing = ", ".join(map(str, item["uncovered_source_lines"])) or "无"
            targets = ", ".join(f"`{row['file']}` {row['symbol']}" for row in item["targets"]) or "无"
            lines.append(f"- `{item['function_id']}` · {item['status']} · 汇编实现 {targets} · 未覆盖源行 {missing}")
            if item["forwarding_only"]:
                lines.append("  - 汇编证据只包含转发或返回。")
        lines.append("")
    categories = {"templates": "整函数模板", "blocks": "代码块模板", "mappings": "指令映射"}
    for item in report["candidates"]:
        lines.append(f"### {item['symbol']} · {item['candidate_id']} / {item['revision']}")
        lines.append("")
        lines.append(f"- 状态 `{item['status']}`" + (f" · {item['reason']}" if item["reason"] else ""))
        if item.get("generation_attempt"):
            lines.append(f"- 本代生成记录 · `{item['generation_attempt']['path']}`")
        for attempt in item.get("generation_history", []):
            lines.append(f"  - {attempt['status']} · `{attempt['receipt']['path']}`"
                         + (f" · {attempt['error']}" if attempt.get('error') else ""))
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
                review = resource.get("contract_review")
                if review:
                    context = review.get("region_id", "整函数")
                    flow = review.get("control_flow")
                    if flow:
                        context += f" · {len(flow['entries'])} 个入口 · {len(flow['exits'])} 个出口"
                        if flow["cycles"]:
                            context += " · " + ", ".join(flow["cycles"])
                    if "covered_source_lines" in resource:
                        context += f" · 覆盖 {len(resource['covered_source_lines'])} 条源位置"
                    lines.append(f"  - 契约证据 · {context} · `{review['semantics']['path']}`")
        for item_coverage in item.get("covered_lookups", []):
            owner = item_coverage["covered_by"]
            checked_lines = ", ".join(map(str, item_coverage["source_lines"]))
            lower = ", ".join(f"`{identifier}`" for identifier in item_coverage["ids"])
            lines.append(f"- {categories[item_coverage['category']]} {lower} · 源行 {checked_lines} "
                         f"· 由{categories[owner['category']]} `{owner['id']}` 覆盖")
        def final_position(target):
            return final_locations.get((item["function_id"], item["candidate_id"], item["revision"],
                                        digest(json.dumps(target, sort_keys=True).encode())))

        for record in item["actual_use"]:
            target = record["target"]
            confirmed = final_position(target)
            label = "最终树实际应用" if confirmed else "候选归档应用"
            target = confirmed or target
            key = (record["id"], record.get("source_lines", []))
            rule = next((entry.get("block_id") for entry in item["resources"][record["category"]]
                         if (entry.get("id"), entry.get("source_lines", [])) == key and entry["status"] == "use"), None)
            named = f"`{record['id']}`" + (f" / `{rule}`" if rule else "")
            lines.append(f"- {label} {named} · `{target['file']}` "
                         f"{target['symbol']} 第 {target['first_line']}–{target['last_line']} 行")
        for record in item["model_work"]:
            planned = item["planned_gaps"][record["index"]]
            source = ", ".join(map(str, planned["source_lines"])) or planned.get("integration", "")
            target = record.get("target")
            confirmed = final_position(target) if target else None
            label = "最终树模型补写" if confirmed else "候选归档模型记录"
            target = confirmed or target
            destination = target["file"] if target else record.get("disposition", "")
            if target and "first_line" in target:
                if target.get("symbol"):
                    destination += " " + target["symbol"]
                destination += f" 第 {target['first_line']}–{target['last_line']} 行"
            references = ", ".join(f"`{value}`" for value in record.get("mapping_references", []))
            guidance = f" · 参考语料 {references}" if references else ""
            lines.append(f"- {label} · {source} · {destination}{guidance} · {record['reason']}")
        lines.append("")
    for item in report["function_dispositions"]:
        lines.append(f"- `{item['function_id']}` · {item['status']} · {item['reason']}")
        for receipt in item.get("fallback_entries", []):
            lines.append(f"  - 已复核的纯 Go 入口回执 `{receipt['path']}`")
    return "\n".join(lines) + "\n"
