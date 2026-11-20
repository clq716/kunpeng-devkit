"""Run and check the first integrated ARM64 differential before propagating an implementation."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from plan9_verify import (add_overlays, arm64_binary, ensure_tree, local_path, named_test_args,
                          relative_path, run_command, test_results, verify_go_environment)
from plan9_workspace import WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

PROFILE_ARGS = ("-traces", "-unit=nanoseconds", "candidate.test", "activation.pprof")


def contract(spec, plan):
    value = spec.get("first_entry")
    if (not isinstance(value, dict)
            or set(value) - {"writable_fixture", "kind"} != {"file", "symbol", "implementation", "test", "overlays"}):
        raise WorkspaceError("Freeze the first production entry, assembly implementation, differential and overlays")
    for target in (value, value["implementation"]):
        file = relative_path(target["file"])
        if (file.suffix not in {".go", ".s"} or file.name.endswith("_test.go")
                or not isinstance(target["symbol"], str) or not target["symbol"].strip()):
            raise WorkspaceError("The first differential must call a named production entry")
    fallback = value.get("kind") == "go_fallback" and "fallback_authorization" in plan
    if fallback:
        from plan9_resources import go_implementation
        if (not go_implementation(value) or not go_implementation(value["implementation"])
                or value["test"] not in plan["differential_tests"]):
            raise WorkspaceError("A Go fallback needs its real Go entry, implementation and named differential")
    elif (not {value["file"], value["implementation"]["file"]}.intersection(plan["write_paths"]) or
            not value["implementation"]["file"].endswith(".s") or value["test"] not in plan["differential_tests"]):
        raise WorkspaceError("Bind the first-entry differential to a planned test and scheduled entry or assembly target")
    if "kind" in value and not fallback and value["kind"] != "initialization_cache":
        from plan9_resources import asm_symbol_name, go_implementation
        target = value["implementation"]
        if (value["kind"] != "assembly_declaration" or not go_implementation(value)
                or not value["symbol"].isidentifier() or not value["symbol"][0].isupper()
                or Path(value["file"]).parent != Path(target["file"]).parent
                or asm_symbol_name(target["symbol"]) != value["symbol"]):
            raise WorkspaceError("A direct assembly entry must implement the same public Go symbol in its package")
    if not isinstance(value["overlays"], list):
        raise WorkspaceError("Expected first-entry test overlays")
    targets = set()
    for overlay in value["overlays"]:
        target = relative_path(overlay["target"])
        if (overlay["source"] not in plan["inputs"] or target in targets or
                not (target.name.endswith("_test.go") or "testdata" in target.parts[:-1])):
            raise WorkspaceError("Freeze each independent first-entry test overlay among the plan inputs")
        targets.add(target)
    return value


def require_current(spec):
    if not any(key in spec for key in ("first_entry", "promotion_from")):
        raise WorkspaceError("Replan this legacy candidate with a v15 first-entry trial before new generation or recording")


def planned_entries(task_plan, task_id, function):
    task = next(task for task in task_plan["tasks"] if task["id"] == task_id)
    return [{key: entry[key] for key in ("entry", "file", "symbol")}
            for entry in task.get("business_entries", []) if function in entry["functions"]]


def configure(ws, task_plan, plan, spec, *, historical=False):
    version = task_plan.get("first_entry_version")
    if version is not None and (type(version) is not int or version != 1):
        raise WorkspaceError("Expected first-entry version 1")
    if version is None and historical and not any(key in spec for key in ("first_entry", "promotion_from")):
        return {}
    require_current(spec)
    if "initialization" in plan and spec.get("first_entry", {}).get("kind") != "initialization_cache":
        raise WorkspaceError("Use the scalar lifecycle only for its declared initialization entry")
    if "promotion_from" in spec:
        if "first_entry" in spec:
            raise WorkspaceError("Choose a first-entry trial or propagation from its passing result")
        evidence = spec["promotion_from"]
        receipt = read_json(verify_ref(ws, evidence))
        pilot_ref = receipt["resource_plan"]
        from plan9_resources import load_plan

        pilot = load_plan(ws, verify_ref(ws, pilot_ref))
        selected = {item["id"] for item in plan["functions"]}
        if pilot.get("initialization") or any(
                review.get("next_action") == "plan_initialization_and_public_cache_consumption"
                and review["function_id"] in selected for review in task_plan.get("business_entry_review", [])):
            raise WorkspaceError("Verify each initialization producer, cache cell and public reader independently")
        if ("first_entry" not in pilot or pilot["task_plan"] != plan["task_plan"]
                or len(pilot["functions"]) != 1
                or pilot["toolchain"] != plan["toolchain"] or pilot["features"] != plan["features"]
                or pilot["first_entry"]["test"] not in plan["differential_tests"]
                or any(item not in plan["inputs"] for item in pilot["inputs"])):
            raise WorkspaceError("Promotion must retain the task plan, frozen differential, inputs and toolchain")
        targets = spec.get("promotion_targets")
        if not isinstance(targets, dict) or set(targets) != {item["id"] for item in plan["functions"]}:
            raise WorkspaceError("Name a planned shared or copied assembly target for each promoted source function")
        original = pilot["first_entry"]["implementation"]
        for target in targets.values():
            if (not isinstance(target, dict) or set(target) != {"file", "symbol"}
                    or not relative_path(target["file"]).name.endswith(".s")
                    or not isinstance(target["symbol"], str) or not target["symbol"]
                    or target != original and target["file"] not in plan["write_paths"]):
                raise WorkspaceError("Schedule the assembly target of each promoted implementation")
        validate(ws, pilot, pilot_ref, evidence, plan["parent_tree"])
        proof = {}
        if task_plan.get("runtime_context"):
            from plan9_public_dispatch import require
            require(ws, spec.get("production_dispatch"), pilot_ref, plan["parent_tree"], pilot)
            proof["production_dispatch"] = spec["production_dispatch"]
        return {"promotion_from": evidence, "promotion_targets": targets, **proof}
    if len(plan["functions"]) != 1:
        raise WorkspaceError("Before batch generation, pass the first real entry for one source and supply promotion_from")
    first = contract(spec, plan)
    region = spec.get("regional_sve")
    entries = planned_entries(task_plan, plan["task_id"], plan["functions"][0]["id"])
    if first.get("kind") == "initialization_cache":
        from plan9_scalar_lifecycle import binding
        route = binding(task_plan, plan["functions"][0]["id"], first, regional=bool(region))
        if historical and route != plan.get("initialization"):
            raise WorkspaceError("The recorded initialization differs from its frozen producer, cell or public reader")
        return {"first_entry": first, "initialization": route}
    for review in task_plan.get("business_entry_review", []):
        if (review.get("next_action") == "plan_initialization_and_public_cache_consumption"
                and review["function_id"] == plan["functions"][0]["id"]
                and (review["consumer"]["file"], review["consumer"]["symbol"]) == (first["file"], first["symbol"])):
            producer = review["producer"]
            raise WorkspaceError(f"{producer['file']}:{producer['line']} stores the result in {producer['cache']} "
                                 "during initialization. This public entry only reads it. A same-stack first entry "
                                 "cannot prove both events.")
    if entries and not any(entry["file"] == first["file"] and entry["symbol"] == first["symbol"]
                           and (not region or region.get("entry") == entry["entry"]) for entry in entries):
        raise WorkspaceError("Exercise the production file and symbol bound to this function's planned business entry")
    if not entries and first.get("kind") == "assembly_declaration" and region and task_plan.get("performance_scope"):
        workloads = read_json(verify_ref(ws, task_plan["performance_scope"]))["workloads"]
        entries = {row[key] for row in workloads for key in ("entry", "default_entry") if key in row}
        if region["entry"] not in entries or region["entry"].split(".")[-1] != first["symbol"]:
            raise WorkspaceError("The direct public entry must match its business entry in the frozen workload")
    return {"first_entry": first}


def requires_writable_fixture(ws, function, observation):
    """Classify the complete scope. A read-only subregion cannot prove its host read-only."""
    from plan9_region_match import region_facts
    from plan9_tests import ASSETS

    readonly = False
    reviewed = (read_json(verify_ref(ws, observation["semantics"])) if observation.get("semantics") else {})
    scopes = [{"id": "function", **reviewed.get("contract", {})}, *reviewed.get("regions", [])]
    suites = read_json(ASSETS / "cases.json")["suites"]
    for index, scope in enumerate(scopes):
        facts = region_facts(scope)
        if facts.get("writable_state") is True or facts.get("writable_slices") is True:
            return True
        effect = facts.get("effects")
        if effect is not None:
            if effect not in ("pure", "read-only"):
                return True
            if index == 0:
                readonly = True
        if any(suite["writable_slices"] and all(facts.get(k) == v for k, v in suite["selectors"].items())
               for suite in suites):
            return True
    writing_suites = {row["family"] for row in suites if row["writable_slices"]}
    used_blocks = {r["id"] for r in function["resources"].get("blocks", []) if r["status"] == "use"}
    if used_blocks:
        for block in read_json(ASSETS.parent / "blocks/index.json")["templates"]:
            match = block.get("region_match", {})
            if block["id"] in used_blocks and match.get("test_family", match.get("family", block["id"])) in writing_suites:
                return True
    used = {r["id"] for r in function["resources"]["templates"] if r["status"] == "use"}
    for item in observation["templates"]["candidates"]:
        if item["id"] in used and item["kind"] == "kernel":
            if item.get("writable_slices") is not False:
                return True
            readonly = True
    return not readonly


def check_writable_fixture(ws, task, plan, observed):
    if not task.get("first_entry_version") and not {"first_entry", "promotion_from"}.intersection(plan):
        return
    needed = any(requires_writable_fixture(ws, function, observed[function["id"]]) for function in plan["functions"])
    if "promotion_from" in plan:
        receipt = read_json(verify_ref(ws, plan["promotion_from"]))
        pilot = read_json(verify_ref(ws, receipt["resource_plan"]))
        if needed and "writable_fixture" not in pilot["first_entry"]:
            raise WorkspaceError("Run a first-entry pilot with independent writable storage before this promotion")
        return
    entry = plan["first_entry"]
    manifest = entry.get("writable_fixture")
    if manifest is None and not needed:
        return
    if not manifest or manifest not in plan["inputs"]:
        raise WorkspaceError("Freeze first_entry.writable_fixture among the inputs, or prove the complete entry read-only")
    from plan9_tests import verify_writable_fixture

    if verify_writable_fixture(ws, manifest, entry) != plan["functions"][0]["id"]:
        raise WorkspaceError("Writable differential fixture belongs to another source function")


def source_span(ws, tree, target):
    from plan9_resources import go_declaration, symbol_text

    name = target["file"]
    source = ws.git_bytes("cat-file", "blob", f"{tree}:{name}").decode("utf-8")
    if name.endswith(".s"):
        start, rows = symbol_text(source, target["symbol"])
    else:
        start, rows = go_declaration(source, target["symbol"], external=target.get("kind") == "assembly_declaration")
    return start, start + len(rows) - 1


def observed(log, entry):
    marker = "PLAN9_FIRST_ENTRY "
    results = []
    isolated = False
    for line in log.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        output = event.get("Output", "")
        if event.get("Test") != entry["test"] or event.get("Action") != "output":
            continue
        if re.fullmatch(r"(?:[^\n]*\.go:\d+:\s*)?PLAN9_WRITABLE_OK", output.strip()):
            isolated = True
        if marker in output:
            item = json.loads(output.split(marker, 1)[1])
            count = "public_reads" if entry.get("kind") == "initialization_cache" else "candidate_calls"
            if (item.get("entry") != entry["symbol"] or item.get("implementation") != entry["implementation"]["symbol"]
                    or any(type(item.get(k)) is not int or item[k] <= 0 for k in (count, "checked_cases"))):
                raise WorkspaceError("First-entry differential did not compare data through the planned implementation")
            results.append(item)
    if "writable_fixture" in entry and not isolated:
        raise WorkspaceError("The named first-entry differential did not complete its independent writable fixture")
    if len(results) != 1 or not test_results(log, [entry["test"]])[1]:
        raise WorkspaceError("Require an executed passing named differential and its observed candidate calls")
    return results[0]


def direct_call_sites(ws, tree, entry):
    """Recognize a pure synchronous forwarder. Use a runtime stack for general Go dispatch."""
    from plan9_resources import GO_COMMENTS_AND_LITERALS, asm_symbol_name, go_declaration

    target = entry["implementation"]
    if Path(target["file"]).parent != Path(entry["file"]).parent or entry.get("kind") == "assembly_declaration":
        return []
    source = ws.git_bytes("cat-file", "blob", f"{tree}:{entry['file']}").decode()
    start, lines = go_declaration(source, entry["symbol"])
    original = "\n".join(lines)
    masked = GO_COMMENTS_AND_LITERALS.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), original)
    core = re.escape(asm_symbol_name(target["symbol"]))
    header, _, body = masked.partition("{")
    # Plain arguments cannot short-circuit, panic while evaluating an expression, or introduce a closure.
    # A parameter/result named like the kernel would shadow its actual declaration.
    if re.search(r"\b" + core + r"\b", header):
        return []
    call = re.fullmatch(r"\s*(?:return\s+)?(" + core + r")\s*\(\s*(?:\w+(?:\s*,\s*\w+)*\s*,?\s*)?\)"
                        r"\s*;?\s*}\s*", body)
    if not call:
        return []
    offset = len(header) + 1 + call.start(1)
    line = start + original.count("\n", 0, offset)
    column = len(original[original.rfind("\n", 0, offset) + 1:offset].encode()) + 1
    return [(line, column)]


class MissingActivationSample(WorkspaceError):
    """The scheduled CPU profiler completed without sampling the required call chain."""


def sampled_entry(traces, package, asm_package, entry):
    """Read same-sample leaf-to-root frames from the locked Go tool's pprof -traces output."""
    from plan9_resources import asm_symbol_name

    target = asm_package + "." + asm_symbol_name(entry["implementation"]["symbol"])
    public = package + "." + entry["symbol"]
    test = re.compile(re.escape(package) + r"(?:_test)?\." + re.escape(entry["test"].split("/")[0]) + r"(?:\.|$)")
    worker_label = re.compile(r"(?m)^plan9\.test:[ \t]+" + re.escape(entry["test"]) + r"$")
    rendered = traces.read_text(encoding="utf-8")
    if not re.search(r"(?m)^Type: cpu$", rendered):
        raise WorkspaceError("Expected CPU samples from the scheduled first-entry binary")
    for sample in re.split(r"(?m)^-+\+-+\s*$", rendered)[1:]:
        # Each positive CPU sample has its own cost line. Labels may appear above that line.
        row = re.search(r"(?m)^\s*[1-9]\d*ns\s+([^\n]+)$", sample)
        if not row:
            continue
        frames = [row[1].strip(), *map(str.strip, sample[row.end():].splitlines())]
        frames = [re.sub(r"\.abi(?:internal|\d+)$", "", f.removesuffix(" (inline)"), flags=re.I)
                  for f in frames if f]
        frames = [re.sub(r"\.\(\*?([^().]+)\)\.", r".\1.", f) for f in frames]
        if target not in frames:
            continue
        callers = frames[frames.index(target):]
        if public != target:
            callers = callers[1:]
        if public in callers:
            parents = callers[callers.index(public) + 1:]
            if any(test.match(frame) for frame in parents) or worker_label.search(sample[:row.start()]):
                return
    raise MissingActivationSample("No CPU sample ties the scheduled assembly to the business entry in its named differential. "
                         "Exercise that entry repeatedly with representative inputs in the external test, then retry")


def checked_coverage(path, package, entry, span, call_sites=()):
    filename = Path(entry["file"]).name
    prefix = package + "/" + filename + ":"
    covered = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            match = re.fullmatch(r"(\d+)\.(\d+),(\d+)\.(\d+)\s+\d+\s+(\d+)", line[len(prefix):])
            if match:
                first_line, first_col, last_line, last_col, count = map(int, match.groups())
                if span[0] <= first_line <= last_line <= span[1] and count:
                    covered.append(((first_line, first_col), (last_line, last_col)))
    if not covered:
        raise WorkspaceError("The named differential never executed the planned production Go entry")
    if call_sites and not any(first <= site < last for site in call_sites for first, last in covered):
        raise WorkspaceError("The named differential did not cover the entry's direct call to the assembly candidate")


def same_target(first, second):
    from plan9_resources import asm_symbol_name
    return (first.get("file") == second.get("file") and first.get("kind") != "data"
            and asm_symbol_name(first.get("symbol", "")) == asm_symbol_name(second.get("symbol", "")))


def assembly_body(ws, tree, target):
    text = ws.git_bytes("cat-file", "blob", f"{tree}:{target['file']}").decode("utf-8")
    return named_assembly_body(text, target["symbol"])


def named_assembly_body(text, symbol):
    from plan9_resources import symbol_text
    _, lines = symbol_text(text, symbol)
    # Keep operands, local labels, ABI/frame, constants and preprocessing inside the body.
    # The entry name and source comments may differ between instances.
    body = [lines[0].partition("(SB)")[2], *lines[1:]]
    return [code for line in body if (code := line.split("//", 1)[0].strip())]


def check_placement(ws, plan, use, tree):
    if "first_entry" in plan:
        targets = {plan["functions"][0]["id"]: plan["first_entry"]["implementation"]}
    elif "promotion_from" in plan:
        receipt = read_json(verify_ref(ws, plan["promotion_from"]))
        pilot = read_json(verify_ref(ws, receipt["resource_plan"]))
        core = pilot["first_entry"]["implementation"]
        expected = assembly_body(ws, receipt["result_tree"], core)
        if assembly_body(ws, tree, core) != expected:
            raise WorkspaceError("The shared pilot implementation changed; run a new first-entry differential")
        targets = plan["promotion_targets"]
        from plan9_resources import asm_symbol_name
        # A direct call is checked in the same package; a copied body must preserve instructions and labels.
        symbol = re.escape(asm_symbol_name(core["symbol"]))
        branch = r"\s+·" + symbol + r"\(SB\)"
        forward = re.compile(r"(?:(?:JMP|B)" + branch + r"|(?:CALL|BL)" + branch + r"\nRET)")
        for target in targets.values():
            body = assembly_body(ws, tree, target)
            if (body != expected and (Path(target["file"]).parent != Path(core["file"]).parent
                                      or not forward.fullmatch("\n".join(body[1:])))):
                raise WorkspaceError("Promoted code must share, call or copy the tested assembly implementation")
    else:
        return
    actual = [row for key in ("uses", "model_gaps", "retained") for row in use.get(key, [])]
    for function, target in targets.items():
        if not any(row["function_id"] == function and same_target(row.get("target") or {}, target) for row in actual):
            raise WorkspaceError("The exercised assembly symbol must implement each declared source range")


def linked_symbol(path, package, target):
    from plan9_resources import asm_symbol_name
    symbol = package + "." + asm_symbol_name(target["symbol"])
    pattern = r"^TEXT " + re.escape(symbol) + r"(?:\.abi[0-9]+)?\(SB\) (.+)$"
    if not any(Path(name).name == Path(target["file"]).name for name in re.findall(
            pattern, path.read_text(encoding="utf-8"), re.MULTILINE)):
        raise WorkspaceError("The test binary does not contain the planned assembly implementation")


def check_archive_toolchain(identity, archived):
    if any(identity.get(key) != value for key, value in archived.items() if key != "reported_flavor"):
        raise WorkspaceError("First-entry differential and candidate build conditions differ")


def activation_method(ws, plan, tree, entry):
    if entry.get("kind") == "initialization_cache":
        if not plan.get("initialization"):
            raise WorkspaceError("The initial scalar value and later public read must be bound in the resource plan")
        return "initialization_cache"
    if entry.get("kind") == "go_fallback" and same_target(entry, entry["implementation"]):
        return "go_entry"
    if plan.get("task_plan"):
        task_plan = read_json(verify_ref(ws, plan["task_plan"]))
        if any(task["id"] == plan["task_id"] and task.get("business_entries") for task in task_plan.get("tasks", [])):
            return "direct_call" if direct_call_sites(ws, tree, entry) else "cpu_profile"
    return None


def validate(ws, plan, plan_ref, evidence, result_tree, archive_toolchain=None):
    if not isinstance(evidence, dict):
        raise WorkspaceError("Pass the first real entry before recording this candidate")
    path = verify_ref(ws, evidence)
    receipt = read_json(path)
    if (receipt.get("schema_version") != 1 or receipt.get("status") != "passed"
            or receipt.get("resource_plan") != plan_ref or receipt.get("result_tree") != result_tree):
        raise WorkspaceError("First-entry result belongs to another resource plan, revision or source tree")
    if runtime := plan.get("runtime_context"):
        from plan9_runtime import run_context
        _, context = run_context(ws.root, runtime)
        if (receipt.get("runtime_context") != runtime or receipt.get("target") != context["target"]
                or receipt.get("runner") != {"native": True}):
            raise WorkspaceError("First-entry differential does not attest the frozen target and process SVE VL")
    entry = contract(plan, plan)
    span = source_span(ws, result_tree, entry)
    source_span(ws, result_tree, entry["implementation"])
    expected = plan["toolchain"]
    identity = receipt["toolchain"]
    check_archive_toolchain(identity, {key: expected[key] for key in
                                      ("binary_sha256", "assembler_sha256", "goexperiment", "goarm64")})
    if archive_toolchain is not None:
        check_archive_toolchain(identity, archive_toolchain)
    files = receipt["files"]
    names = {"build.log", "package.log", "candidate.test", "differential.jsonl", "implementation.log"}
    commands = {"build", "package", "implementation", "test"}
    fallback = entry.get("kind") == "go_fallback"
    if not fallback:
        names.update(("asmdecl.log", "linked.log"))
        commands.update(("asmdecl", "linked"))
        if "frame" in receipt.get("exit_codes", {}):
            names.add("frame.log")
            commands.add("frame")
    method = activation_method(ws, plan, result_tree, entry)
    precise = receipt.get("activation") == "gdb_after_profile"
    if precise and (method != "cpu_profile" or fallback or receipt.get("runner") != {"native": True}):
        raise WorkspaceError("Debugger activation requires a native first-entry assembly differential")
    if not precise and receipt.get("activation") != method:
        raise WorkspaceError("The first-entry receipt lacks the scheduled proof of execution")
    if method == "initialization_cache":
        from plan9_public_dispatch import require
        require(ws, [receipt.get("production_dispatch")], plan_ref, result_tree, plan)
    if method == "cpu_profile":
        if receipt.get("profile_command") != [plan["toolchain"]["path"], "tool", "pprof", *PROFILE_ARGS]:
            raise WorkspaceError("First-entry CPU stacks must be decoded by the scheduled Go tool")
        names.update(("activation.pprof", "activation-test.jsonl", "activation-traces.log"))
        commands.update(("activation-test", "activation-traces"))
    if precise:
        names.update(("activation-request.json", "activation-debug.jsonl", "activation-pc.json"))
        commands.add("activation-debug")
    if entry.get("kind") == "assembly_declaration":
        names.add("go-files.log")
        commands.add("go-files")
    elif entry["file"].endswith(".go"):
        names.add("entry.cover")
    if (set(files) != names or receipt.get("exit_codes") != dict.fromkeys(commands, 0)
            or any(verify_ref(ws, files[name]) != path.parent / name for name in names)
            or not arm64_binary(path.parent / "candidate.test")):
        raise WorkspaceError("First-entry receipt requires the compiled ARM64 binary and all successful raw checks")
    if fallback:
        target = entry["implementation"]
        checked_fallback_target(ws, result_tree, target)
        checked_coverage(path.parent / "entry.cover", (path.parent / "implementation.log").read_text().strip(),
                         target, (target["first_line"], target["last_line"]))
    else:
        linked_symbol(path.parent / "linked.log", (path.parent / "implementation.log").read_text().strip(),
                      entry["implementation"])
        if plan.get("regional_sve") and plan.get("runtime_context"):
            from plan9_frame_writes import from_source
            target = entry["implementation"]
            source = ws.git_bytes("cat-file", "blob", f"{result_tree}:{target['file']}").decode()
            from_source((path.parent / "linked.log").read_text(), source, target["symbol"])
    if "go-files.log" in files and Path(entry["file"]).name not in (path.parent / "go-files.log").read_text().splitlines():
        raise WorkspaceError("The public Go declaration file was not selected for this ARM64 build")
    package = (path.parent / "package.log").read_text().strip()
    if "entry.cover" in files:
        sites = direct_call_sites(ws, result_tree, entry) if method == "direct_call" else ()
        checked_coverage(path.parent / "entry.cover", package, entry, span, sites)
    if method == "cpu_profile":
        if not (path.parent / "activation.pprof").stat().st_size:
            raise WorkspaceError("Missing first-entry CPU profile")
        observed(path.parent / "activation-test.jsonl", entry)
        asm_package = (path.parent / "implementation.log").read_text().strip()
        try:
            sampled_entry(path.parent / "activation-traces.log", package, asm_package, entry)
        except MissingActivationSample:
            if not precise:
                raise
            from plan9_entry_trace import check
            check(path.parent, package, asm_package, entry)
            if observed(path.parent / "activation-debug.jsonl", entry) != receipt["observation"]:
                raise WorkspaceError("Debugger differential observations differ from the successful first entry")
        else:
            if precise:
                raise WorkspaceError("The supplied CPU profile already establishes this entry")
    if observed(path.parent / "differential.jsonl", entry) != receipt["observation"]:
        raise WorkspaceError("First-entry observation differs from the named differential output")


def run(ws, plan_path, result_tree, output, qemu=None, timeout=300):
    from plan9_resources import load_plan

    path = ws.path(plan_path)
    plan = load_plan(ws, path, current_catalog=True)
    if "first_entry" not in plan:
        raise WorkspaceError("Use a frozen single-source first-entry trial plan")
    entry = contract(plan, plan)
    tree = ws.tree(result_tree)
    changes = set(ws.git("diff", "--name-only", "--no-renames", plan["parent_tree"], tree, "--").splitlines())
    target = entry["implementation"]
    if not changes <= set(plan["write_paths"]) or not {entry["file"], target["file"]}.intersection(changes):
        raise WorkspaceError("Test a changed production entry or assembly implementation within the scheduled task")
    span = source_span(ws, tree, entry)
    source_span(ws, tree, target)
    out = ws.fresh_path(output)
    if (out.is_relative_to(ws.repo) or any((parent / ".git").exists() for parent in out.parents
                                          if ws.root in parent.parents)):
        raise WorkspaceError("Store first-entry evidence outside the candidate repository")
    out.mkdir(parents=True)
    try:
        return run_trial(ws, path, plan, tree, span, out, qemu, timeout)
    except (WorkspaceError, OSError, ValueError, subprocess.SubprocessError) as error:
        # The source tree can be an uncommitted snapshot. Keep its patch with a failing input and log.
        patch = out / "tested.patch"
        patch.write_bytes(ws.git_bytes("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
                                      "--no-textconv", plan["parent_tree"], tree, "--"))
        write_json(out / "failure.json", {"status": "failed", "resource_plan": ref(ws, path),
                   "result_tree": tree, "parent_tree": plan["parent_tree"], "error": str(error),
                   "files": {item.name: ref(ws, item) for item in out.iterdir() if item.is_file()}})
        raise


def run_trial(ws, path, plan, tree, span, out, qemu, timeout):
    from plan9_replay import fingerprint, in_directory, replace_project_path
    from plan9_resources import asm_symbol_name

    live_target = None
    if runtime := plan.get("runtime_context"):
        from plan9_runtime import measured_target, run_context
        _, context = run_context(ws.root, runtime)
        live_target = measured_target()
        if qemu or live_target != context["target"]:
            raise WorkspaceError("Run the first-entry differential natively on the sealed target with the same SVE VL")
    entry = plan["first_entry"]
    target = entry["implementation"]
    codes = {}
    method = activation_method(ws, plan, tree, entry)

    def execute(label, argv, filename, directory=None):
        code = run_command([str(arg) for arg in argv], directory or cwd, env, out / filename, timeout)
        codes[label] = code
        if code:
            raise WorkspaceError(f"First-entry {label} failed ({code}), see {out / filename}")

    fallback = entry.get("kind") == "go_fallback"
    with tempfile.TemporaryDirectory(dir=out, prefix=".run-") as work:
        checkout = ws.checkout(tree, Path(work) / "source")
        installed = add_overlays(ws, checkout, entry)
        cwd = local_path(checkout, str(Path(entry["file"]).parent))
        tool = plan["toolchain"]
        go = tool["path"]
        locked_cwd = Path(tool["build_cwd"]).relative_to(ws.repo)
        asmflags = [replace_project_path(v, ws.repo, checkout) for v in tool["asmflags"]]
        build = read_json(verify_ref(ws, plan["task_plan"]))["build_context"]
        settings = {k: replace_project_path(v, ws.repo, checkout) for k, v in build.get("env", {}).items()}
        identity, context = fingerprint(go, in_directory(checkout, str(locked_cwd)), asmflags,
                                        tool["reported_flavor"], checkout, settings)
        if any(context[k] != tool[k] for k in ("binary_sha256", "assembler_sha256", "goexperiment", "goarm64")):
            raise WorkspaceError("The first-entry run must use the inspected assembler and target settings")
        env = {**ws.env, **settings, "GOOS": "linux", "GOARCH": "arm64", "GOTOOLCHAIN": "local"}
        effective = json.loads(subprocess.check_output(
            [go, "env", "-json", "GOWORK", "GOMOD", "GOFLAGS", "GOARCH", "GOOS"],
            cwd=cwd, env=env, timeout=timeout))
        verify_go_environment(ws, checkout, cwd, {}, effective, "arm64")
        tags = build["tags"]
        flags = ["-tags=" + ",".join(tags)] if tags else []
        if asmflags:
            # Scope explicit assembler options to the inspected production package even when the entry is a caller.
            package = subprocess.check_output([go, "list", *flags, "."], cwd=checkout / locked_cwd, env=env,
                                              text=True, timeout=timeout).strip()
            flags.append("-asmflags=" + package + "=" + shlex.join(asmflags))
        binary = out / "candidate.test"
        profile = out / "entry.cover"
        direct = entry.get("kind") == "assembly_declaration"
        coverage = entry["file"].endswith(".go") and not direct
        if direct:
            execute("go-files", [go, "list", *flags, "-f", "{{range .GoFiles}}{{println .}}{{end}}", "."], "go-files.log")
            if Path(entry["file"]).name not in (out / "go-files.log").read_text().splitlines():
                raise WorkspaceError("The public Go declaration file was not selected for this ARM64 build")
        execute("package", [go, "list", *flags, "."], "package.log")
        asm_dir = local_path(checkout, str(Path(target["file"]).parent))
        if asm_dir == cwd:
            os.link(out / "package.log", out / "implementation.log")
            codes["implementation"] = codes["package"]
        else:
            execute("implementation", [go, "list", *flags, "."], "implementation.log", asm_dir)
        if fallback and asm_dir != cwd:
            packages = [(out / name).read_text().strip() for name in ("package.log", "implementation.log")]
            flags.append("-coverpkg=" + ",".join(packages))
        if not fallback:
            execute("asmdecl", [go, "vet", "-asmdecl", *flags, "."], "asmdecl.log", asm_dir)
        execute("build", [go, "test", "-c", "-vet=off", *(["-cover", "-covermode=count"] if coverage else []),
                          *flags, "-o", binary, "."], "build.log")
        if not arm64_binary(binary):
            raise WorkspaceError("First-entry build did not produce a linux/arm64 binary")
        asm_package = (out / "implementation.log").read_text().strip()
        selected = "^" + re.escape(asm_package + "." + asm_symbol_name(target["symbol"])) + r"(\.abi[0-9]+)?$"
        if not fallback:
            execute("linked", [go, "tool", "objdump", "-s", selected, binary], "linked.log")
            linked_symbol(out / "linked.log", asm_package, target)
            if plan.get("regional_sve") and plan.get("runtime_context"):
                execute("frame", [sys.executable, "-B", Path(__file__).with_name("plan9_frame_writes.py"),
                                  out / "linked.log", checkout / target["file"], target["symbol"]], "frame.log")
        runner = []
        if qemu:
            executable = Path(qemu).resolve(strict=True)
            runner = [str(executable)]
        args = named_test_args({}, {"tests": [entry["test"]]})
        trial = [go, "tool", "test2json", "-p", ".", *runner, binary, "-test.v", "-test.count=1", *args]
        execute("test", [*trial, *(["-test.coverprofile=" + str(profile)] if coverage else [])], "differential.jsonl")
        if method == "cpu_profile":
            raw = out / "activation.pprof"
            execute("activation-test", [*trial, "-test.cpuprofile=" + str(raw)], "activation-test.jsonl")
            execute("activation-traces", [go, "tool", "pprof", *PROFILE_ARGS], "activation-traces.log", out)
            package = (out / "package.log").read_text().strip()
            try:
                sampled_entry(out / "activation-traces.log", package, asm_package, entry)
            except MissingActivationSample:
                if qemu or fallback or os.uname().machine not in {"aarch64", "arm64"}:
                    raise
                from plan9_entry_trace import request
                debugger = shutil.which("gdb")
                if not debugger:
                    raise WorkspaceError("The CPU profile missed this call; native GDB is required to observe it")
                observed(out / "activation-test.jsonl", entry)
                req = out / "activation-request.json"
                write_json(req, request(out, package, asm_package, entry))
                env["PLAN9_FIRST_ENTRY_REQUEST"] = str(req)
                backend = Path(__file__).with_name("plan9_entry_trace.py").resolve()
                execute("activation-debug", [go, "tool", "test2json", "-p", ".", debugger, "-nx", "-nh",
                        "--batch", "-q", "-iex", "set auto-load off", "-x", backend, "--args", binary,
                        "-test.v", "-test.count=1", *args], "activation-debug.jsonl")
        ensure_tree(ws, checkout, tree, installed)
        observation = observed(out / "differential.jsonl", entry)
        if coverage:
            checked_coverage(profile, (out / "package.log").read_text().strip(), entry, span)
    plan_ref = ref(ws, path)
    value = {"schema_version": 1, "status": "passed", "resource_plan": plan_ref, "result_tree": tree,
             "observation": observation, "exit_codes": codes, "toolchain": identity,
             "runner": {"path": str(executable), "sha256": sha256_file(executable)} if qemu else {"native": True},
             "files": {p.name: ref(ws, p) for p in out.iterdir()}}
    if live_target:
        value.update(runtime_context=runtime, target=live_target)
    if method:
        value["activation"] = "gdb_after_profile" if "activation-debug" in codes else method
    if method == "initialization_cache":
        from plan9_public_dispatch import find_dispatch, receipt_catalog
        value["production_dispatch"] = find_dispatch(ws, receipt_catalog(ws), plan_ref, tree, plan["functions"][0]["id"],
                                                     {k: entry[k] for k in ("file", "symbol")})
    if method == "cpu_profile":
        value["profile_command"] = [go, "tool", "pprof", *PROFILE_ARGS]
    path = out / "first-entry.json"
    write_json(path, value)
    evidence = ref(ws, path)
    try:
        validate(ws, plan, plan_ref, evidence, tree)
    except (WorkspaceError, OSError, ValueError):
        path.unlink()
        raise
    return {"status": "passed", "first_entry_receipt": evidence}


def checked_fallback_target(ws, tree, target):
    from plan9_resources import go_body_has_code, verified_target

    blob, _ = verified_target(ws, tree, {target["file"]}, target)
    start, end = source_span(ws, tree, target)
    if (not start <= target["first_line"] <= target["last_line"] <= end or
            not go_body_has_code(blob.decode(), target, {"first_line": start})):
        raise WorkspaceError("Locate executable fallback code inside its declared Go function")


def fallback_plan(ws, active, task_plan, spec, tree):
    """Bind the approved fallback to the same inspection and named entry as its ordinary task."""
    from plan9_regional import checked_inspection
    from plan9_resources import test_names

    if task_plan.get("full_assembly"):
        raise WorkspaceError("The full_assembly contract requires an assembly implementation")
    inspection = read_json(verify_ref(ws, spec["inspection"]))
    observations = checked_inspection(ws, spec["inspection"], active, task_plan, [active])
    function, task_id = spec["function_id"], inspection["task_id"]
    entry = spec["first_entry"]
    if (function not in observations or entry.get("kind") != "go_fallback"
            or not test_names([entry["test"]]) or not any(
                (item["entry"], item["file"], item["symbol"]) == (spec["entry"], entry["file"], entry["symbol"])
                for item in planned_entries(task_plan, task_id, function))):
        raise WorkspaceError("Bind the Go fallback to this inspected source and its exact planned business entry")
    scope = read_json(verify_ref(ws, task_plan["performance_scope"]))
    grants = [item for item in scope.get("pure_go_fallbacks", [])
              if (item["function_id"], item["entry"]) == (function, spec["entry"])]
    if (len(grants) != 1 or grants[0].get("allowed") is not True or grants[0].get("source") not in ("user", "delegated")
            or not str(grants[0].get("id") or "").strip() or not str(grants[0].get("reason") or "").strip()):
        raise WorkspaceError("Missing an unambiguous scoped Stage 3 decision permitting this Go fallback")
    proof = verify_ref(ws, grants[0]["evidence"])
    if proof.is_relative_to(ws.repo) or not proof.stat().st_size:
        raise WorkspaceError("Retain the original Stage 3 user decision or delegation in the work directory")
    inputs = [item["source"] for item in entry["overlays"]]
    if entry.get("writable_fixture"):
        inputs.append(entry["writable_fixture"])
    if any(verify_ref(ws, item).is_relative_to(ws.repo) for item in inputs):
        raise WorkspaceError("Keep external fallback test inputs in the work directory")
    task = next(row for row in task_plan["tasks"] if row["id"] == task_id)
    plan = {"task_plan": active, "task_id": task_id, "functions": [{"id": function, "resources": {"templates": []}}],
            "parent_tree": inspection["parent_tree"], "features": inspection["features"],
            "toolchain": inspection["toolchain"], "write_paths": task["write_paths"],
            "differential_tests": [entry["test"]], "inputs": inputs, "first_entry": entry,
            "fallback_authorization": grants[0], "spec": spec}
    if task_plan.get("runtime_context"):
        plan["runtime_context"] = task_plan["runtime_context"]
    contract(plan, plan)
    if Path(plan["toolchain"]["path"]).resolve() != Path(task_plan["build_context"]["go"]).resolve():
        raise WorkspaceError("Use the project Go locked in the active plan for the Go fallback")
    checked_fallback_target(ws, tree, entry["implementation"])
    check_writable_fixture(ws, task_plan, plan, observations)
    return plan


def fallback_root(ws, active):
    return ws.path("reports/plan9-fallbacks") / active["sha256"]


def run_fallback(ws, args):
    from plan9_tasks import active_plan

    active, task = active_plan(ws, required=True)
    tree = ws.tree(args.result_tree)
    spec = read_json(ws.path(args.spec))
    plan = fallback_plan(ws, active, task, spec, tree)
    folder = fallback_root(ws, active)
    folder.mkdir(parents=True, exist_ok=True)
    trial = Path(tempfile.mkdtemp(dir=folder, prefix="trial-"))
    plan_path = trial / "plan.json"
    write_json(plan_path, plan)
    out = trial / "evidence"
    out.mkdir()
    try:
        return run_trial(ws, plan_path, plan, tree, source_span(ws, tree, plan["first_entry"]),
                         out, args.qemu, args.timeout)
    except (WorkspaceError, OSError, ValueError, subprocess.SubprocessError) as error:
        write_json(out / "failure.json", {"status": "failed", "result_tree": tree, "error": str(error),
                                          "resource_plan": ref(ws, plan_path)})
        raise


def verified_fallback(ws, active, task, receipt_ref, *, final_tree=None):
    receipt_path = verify_ref(ws, receipt_ref)
    receipt = read_json(receipt_path)
    plan_path = verify_ref(ws, receipt["resource_plan"])
    if (receipt_path.name != "first-entry.json" or receipt_path.parent.name != "evidence"
            or receipt_path.parents[2] != fallback_root(ws, active) or plan_path != receipt_path.parents[1] / "plan.json"):
        raise WorkspaceError("Use the fallback-entry receipt archived under the active task plan")
    tree = receipt["result_tree"]
    if final_tree is not None and tree != final_tree:
        raise WorkspaceError("Repeat the fallback differential on the selected final tree")
    saved = read_json(plan_path)
    plan = fallback_plan(ws, active, task, saved["spec"], tree)
    if plan != saved:
        raise WorkspaceError("Go fallback authorization, inspection or test inputs changed")
    validate(ws, plan, receipt["resource_plan"], receipt_ref, tree)
    return plan
