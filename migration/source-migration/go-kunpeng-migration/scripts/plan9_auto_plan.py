"""Bind an inspected opportunity to a shared entry trial and seal its generation plan."""

import fcntl
import hashlib
import json
import tempfile
from pathlib import Path
from statistics import median

from plan9_regional import region_lines, regional_resources
from plan9_resources import CLASSES, freeze_plan, read_semantics, verify_block_contract
from plan9_workspace import WorkspaceError, read_json, verify_ref, write_json


def trial_for_region(trial, region_id):
    """Pick the predeclared workload for this source region on all comparison arms."""
    choices = trial.get("region_workloads", {})
    if not isinstance(choices, dict):
        raise WorkspaceError("Use a mapping of exact source regions to frozen workload bindings")
    if region_id not in choices:
        return trial
    choice = choices[region_id]
    allowed = {"input", "activity_input", "source_oracle", "source_effect_fields", "first_entry"}
    if not isinstance(choice, dict) or "input" not in choice or choice.keys() - allowed:
        raise WorkspaceError("Select the regional input and its own evidence before generation")
    driver = dict(trial.get("comparison", {}))
    needs_source = bool(driver.get("source_oracle"))
    for key in allowed - {"first_entry"}:
        driver.pop(key, None)
        if key in choice:
            if choice[key] not in trial["inputs"]:
                raise WorkspaceError("Bind each regional workload file in the task's frozen inputs")
            driver[key] = choice[key]
    if (needs_source and not driver.get("source_oracle") or
            ("source_oracle" in driver) != ("source_effect_fields" in driver)):
        raise WorkspaceError("Bind the regional input's own source oracle and effect fields")
    pilot = choice.get("first_entry", {})
    if not isinstance(pilot, dict) or pilot.keys() - {"test", "overlays", "writable_fixture"}:
        raise WorkspaceError("A regional workload must retain the same production and assembly entries")
    return {**trial, "comparison": driver, "first_entry": {**trial["first_entry"], **pilot}}


def entry_trials(workspace, task):
    bindings = {(name, row["entry"]): row for row in task.get("business_entries", [])
                for name in row["functions"]}
    trials = {}
    for trial in task.get("entry_trials", []):
        key = trial["function_id"], trial["entry"]
        entry = bindings.get(key)
        pilot = trial["first_entry"]
        if (key in trials or not entry or not trial["package"].isidentifier()
                or (pilot.get("file"), pilot.get("symbol")) != (entry["file"], entry["symbol"])
                or pilot["implementation"]["file"] not in task["write_paths"]):
            raise WorkspaceError("Bind each entry trial to one owned function, public entry and implementation file")
        if not trial["inputs"]:
            raise WorkspaceError("Freeze a representative input for the shared entry trial")
        for reference in trial["inputs"]:
            verify_ref(workspace, reference)
        choices = trial.get("region_workloads", {})
        if not isinstance(choices, dict):
            raise WorkspaceError("Region workloads must be keyed by source region")
        for region in choices:
            selected = trial_for_region(trial, region)
            issue = entry_trial_issue(selected, task)
            if issue:
                raise WorkspaceError(issue)
        trials[key] = trial
    return trials


def entry_trial_issue(trial, task):
    """Report a prerequisite shared by all opportunities at this entry before fan-out."""
    from plan9_first_entry import contract

    if trial is None:
        return "Supply an entry trial for this source function and production entry"
    pilot = trial["first_entry"]
    missing = sorted({"file", "symbol", "implementation", "test", "overlays"} - pilot.keys())
    if missing:
        return "Missing first_entry fields: " + ", ".join(missing)
    try:
        contract(trial, {"write_paths": task["write_paths"], "inputs": trial["inputs"],
                         "differential_tests": [pilot["test"]]})
    except (KeyError, TypeError, ValueError) as exc:
        return str(exc)
    return None


def execution_order(ws, plan, queued):
    """Start the measured vector entry's local/whole experiment before unrelated jobs."""
    if not plan.get("runtime_context"):
        return sorted(queued)
    from plan9_verify import benchmark_samples

    costs = {}
    if plan.get("baseline"):
        baseline = read_json(verify_ref(ws, plan["baseline"]))
        for row in baseline.get("results", []):
            if row["status"] == "measured":
                for workload in row["workloads"]:
                    samples = benchmark_samples(verify_ref(ws, workload["samples"]), workload["benchmark"])
                    entry = workload["entry"]
                    costs[entry] = max(costs.get(entry, 0), median(samples))
    function_costs = {}
    for task in plan["tasks"]:
        for entry in task.get("business_entries", []):
            for function in entry["functions"]:
                function_costs[function] = max(function_costs.get(function, 0), costs.get(entry["entry"], 0))
    vector_regions = {}
    for key, (_, _, _, _, region) in queued.items():
        if region.get("isa") == "sve" and region.get("scope") not in {"whole_function", "complete_loop"}:
            vector_regions.setdefault(key[0], []).append((key, region))
    pairs = {}
    for key, (_, _, _, source, loop) in queued.items():
        if loop.get("scope") != "complete_loop" or loop.get("isa") != "sve":
            continue
        children = {c["region_id"] for c in loop["children"]}
        lines = set(loop["source_lines"])
        inner = [k for k, region in vector_regions.get(source["id"], []) if region["region_id"] in children
                 or region.get("source_lines") and set(region["source_lines"]) <= lines]
        if inner:
            child = min(inner, key=lambda k: (queued[k][4].get("generation_route") not in {"candidate", "instantiate"}, k))
            pair = (key[0], key[1])
            for candidate, position in ((child, 0), (key, 1)):
                pairs[candidate] = min(pairs.get(candidate, (pair, position)), (pair, position))
    def rank(key):
        region = queued[key][4]
        priority = 0 if key in pairs else 1 if region.get("isa") == "sve" else 2
        return (priority, -function_costs.get(key[0], 0), *pairs.get(key, ((key[0], key[1]), 0)), key)
    return sorted(queued, key=rank)


def candidate_id(inspection, source, region, entry):
    identity = [inspection, source["id"], region["region_id"], region.get("template_id"), entry]
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return "region-" + hashlib.sha256(encoded).hexdigest()[:32]


def block_rejection(ws, source, region):
    """A template match without a checked binding remains a model opportunity."""
    if not region.get("template_id") or region.get("generation_route") == "instantiate":
        return None
    review = read_semantics(ws, source.get("semantics"), source["context"]) or {}
    reviews = {row["id"]: row for row in review.get("regions", [])}
    matches = {row["region_id"]: row for row in (source.get("match") or {}).get("regions", [])}
    binding = {"id": region["template_id"], "region_id": region["region_id"],
               "fixed_kernel_trial": region.get("generation_route") == "candidate"}
    try:
        verify_block_contract(source, reviews, matches, binding, sorted(region_lines(source, region)))
    except WorkspaceError as exc:
        return str(exc)
    return None


def check_alternative(ws, inspection, source, region, rejection):
    if rejection.get("contract_error"):
        if block_rejection(ws, source, region) != rejection["contract_error"]:
            raise WorkspaceError("The alternate model route requires a reproducible template contract rejection")
    else:
        from plan9_sve_execution import read_attempt

        attempt = read_attempt(ws, rejection["attempt"])
        if (attempt["inspection"] != inspection or attempt["function_id"] != source["id"]
                or attempt["region_id"] != region["region_id"] or attempt["template_id"] != region["template_id"]
                or attempt["status"] != "generation_failed"
                or [c["name"] for c in attempt["commands"]] != ["generate"]):
            raise WorkspaceError("The alternate model route requires the failed fixed generator for this opportunity")


def verify_alternative(ws, inspection, observations, regional, generation):
    from plan9_regional import opportunities

    source = observations[regional["function_id"]]
    region = next((row for row in opportunities(source) if row["region_id"] == regional["region_id"]
                   and row.get("template_id") == regional["template_id"]), None)
    if region is None:
        raise WorkspaceError("No original opportunity for the template rejection")
    check_alternative(ws, inspection, source, region, generation["template_rejection"])


def resource_spec(ws, inspection, source, region, trial, *, revision, rejection=None):
    """Use eligible, nonoverlapping concrete slots; leave exact gaps for the model."""
    trial = trial_for_region(trial, region["region_id"])
    scope = region.get("scope", "region")
    lines = region_lines(source, region)
    all_lines = set(map(int, source["instructions"]))
    if scope == "whole_function":
        lines = all_lines.copy()
    if not lines or lines - all_lines:
        raise WorkspaceError("Resolve the source extent of the detected opportunity before generation")
    template = region.get("template_id")
    route = region.get("generation_route", "compose")
    if rejection:
        check_alternative(ws, inspection, source, region, rejection)
        route = "compose"
    elif template and route != "instantiate":
        error = block_rejection(ws, source, region)
        if error:
            rejection = {"contract_error": error}
            route = "compose"
    name = candidate_id(inspection, source, region, trial["entry"])
    target = trial["first_entry"]["implementation"]
    # The local and complete-loop alternatives coexist in the same linked binary.
    symbol = target["symbol"].removeprefix("·").removesuffix("(SB)") + "_" + name.removeprefix("region-")
    asm_symbol = symbol + "SVE" if route == "candidate" else symbol
    pilot = dict(trial["first_entry"], implementation={**target, "symbol": "·" + asm_symbol})
    generation = {"mode": route, "function": symbol, "package": trial["package"]}
    if rejection:
        generation["template_rejection"] = rejection
    resources = {k: [] for k in CLASSES}
    covered = set()
    if route == "instantiate":
        row = {"status": "use", "id": template, "reason": "The inspected kernel matches this scope"}
        if scope == "complete_loop":
            row.update(region_id=region["region_id"], source_lines=sorted(lines))
        resources["templates"].append(row)
        generation["template_id"] = template
        covered.update(lines)
    else:
        generation["blocks"] = []
        inventory = regional_resources(source, region, ws)
        if route == "candidate":
            generation.update(source_function=source["id"], region=region["region_id"], template_id=template)
            resources["blocks"].append({"id": template, "region_id": region["region_id"], "source_lines": sorted(lines),
                                         "fixed_kernel_trial": True,
                                         "status": "use", "reason": "Pinned binding for this generated kernel"})
            covered.update(lines)
            generation["blocks"].append(template)
        if route == "compose":
            for block in inventory["reusable_blocks"]:
                for hit in block["source_matches"]:
                    positions = set(hit["source_lines"])
                    if not hit.get("region_id") or not positions or positions & covered:
                        continue
                    if rejection and hit["region_id"] == region["region_id"] and block["id"] == template:
                        continue
                    resources["blocks"].append({"id": block["id"], "status": "use", **hit,
                                                "reason": "Checked block and host contract in this bounded region"})
                    generation["blocks"].append(block["id"])
                    covered.update(positions)
            for rule in inventory["executable_mappings"]:
                positions = set(rule["source_lines"])
                if positions & covered:
                    continue
                resources["mappings"].append({"id": rule["corpus_id"], "block_id": rule["id"], "status": "use",
                                               "source_lines": sorted(positions), "reason": "Exact executable source mapping"})
                generation["blocks"].append(rule["id"])
                covered.update(positions)
    for row in source["templates"]["candidates"]:
        if row["kind"] == "kernel" and not any(item["id"] == row["id"] for item in resources["templates"]):
            resources["templates"].append({"id": row["id"], "status": "reference",
                                           "reason": "Other kernel contract retained as a reference for this independent trial"})
    for rows in resources.values():
        if not rows:
            rows.append({"status": "inapplicable", "reason": "No applicable executable binding in this candidate's source range"})
    missing = sorted(lines - covered)
    function = {"id": source["id"], "resources": resources, "model_gaps": []}
    if missing:
        function["model_gaps"].append({"source_lines": missing, "reason": "Implement remaining scoped computation, exits and commits"})
    if outside := sorted(all_lines - lines):
        function["retained"] = [{"source_lines": outside, "reason": "Outside this independently scheduled region"}]
    return {"candidate_id": name, "revision": revision, "inspection": inspection, "generation": generation,
            "functions": [function], "regional_sve": {"function_id": source["id"], "region_id": region["region_id"],
                                                       "template_id": template, "entry": trial["entry"]},
            "first_entry": pilot, "differential_tests": [pilot["test"]],
            "inputs": trial["inputs"]}


def freeze_automatic(ws, root, inspection, source, region, trial, *, revision=1, rejection=None):
    spec = resource_spec(ws, inspection, source, region, trial, revision=revision, rejection=rejection)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        path = Path(temporary) / "spec.json"
        write_json(path, spec)
        return freeze_plan(ws, path)["resource_plan"]


def record_start(ws, frozen, reference):
    """Link the immutable, fully specified plan before the first generator invocation."""
    path = ws.root / "reports" / "source_changes.txt"
    if ws.path(path) != path or path.is_relative_to(ws.repo):
        raise WorkspaceError("Keep the candidate history in the migration reports")
    path.parent.mkdir(exist_ok=True)
    marker = "resource-plan " + reference["sha256"]
    region = frozen["regional_sve"]
    fields = (frozen["candidate_id"], str(frozen["revision"]), region["function_id"], region["region_id"],
              region["entry"], frozen["generation"]["mode"], reference["path"])
    with path.open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        if any(line.startswith(marker + " ") for line in log):
            return
        log.write("\n" + marker + " " + json.dumps(fields, ensure_ascii=False) + "\n")
