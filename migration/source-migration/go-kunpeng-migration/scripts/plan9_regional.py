"""Keep bounded SVE candidates independent of whole-function selection."""

from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json


def automatic_opportunities(function):
    analysis = function.get("automatic_regions") or {}
    for item in analysis.get("stage4_handoff", {}).get("functions", []):
        if item["function_id"] != function["id"]:
            continue
        if "sve_execution" in item:
            yield from item["sve_execution"]
            continue
        for group in item["sve_candidates"]:
            representative = group["representative_region_id"]
            occurrence = next(found for found in group["occurrences"] if found["region_id"] == representative)
            yield {"function_id": function["id"], "region_id": representative, "isa": "sve",
                   "template_id": group["template_id"], "family": group["family"],
                   "blocks": occurrence["blocks"], "host_status": occurrence["host_status"],
                   "host_blockers": occurrence["host_blockers"]}


def regional_key(item):
    return item["region_id"], item.get("template_id")


def region_lines(observed, region):
    """Keep source ownership bounded even when a CFG match lacks explicit line numbers."""
    if region.get("source_lines"):
        return set(region["source_lines"])
    lines = {row["line"] for row in region.get("evidence", []) if isinstance(row, dict) and "line" in row}
    if not lines and region.get("blocks") and observed.get("scope"):
        from plan9_resources import region_positions
        lines = {line for _, line in region_positions(region, observed["scope"]["functions"][0])}
    return lines


def regional_resources(observed, region, ws=None):
    """Project inspected matches onto this source range for every delegation scope."""
    from plan9_blocks import DEFAULT_BLOCKS, binding_contract, candidate_contract
    from plan9_resources import verify_block_contract

    lines = region_lines(observed, region)
    matches = {item["region_id"]: item for item in (observed.get("match") or {}).get("regions", [])}
    inspected_blocks = {item["id"] for result in observed.get("blocks", []) for item in result["templates"]}
    reviewed = {}
    if ws and observed.get("semantics"):
        reviewed = {item["id"]: item for item in read_json(verify_ref(ws, observed["semantics"]))["regions"]}
    locations, references = {}, {}
    for hit in automatic_opportunities(observed):
        positions = region_lines(observed, hit)
        template = hit.get("template_id")
        if template and positions and positions <= lines:
            references[hit["region_id"], template] = {
                "region_id": hit["region_id"], "template_id": template, "source_lines": sorted(positions),
                "reason": "CFG 区域命中，组合前需核对当前宿主和区域契约"}
    for key in sorted(matches.keys() | reviewed.keys()):
        match = matches.get(key, {})
        review = reviewed.get(key, {})
        positions = region_lines(observed, review or match)
        if not positions or not positions <= lines:
            continue
        ids = {v["template_id"] for family in match.get("families", []) if family["status"] == "matched"
               for v in family["variants"] if v["status"] == "candidate"}
        ids.update(inspected_blocks.intersection(review.get("templates", {})))
        for template in sorted(ids):
            # Check the same conditions that will be enforced at formal adoption.
            try:
                verify_block_contract(observed, reviewed, matches, {"id": template, "region_id": key}, sorted(positions))
            except WorkspaceError as error:
                references[key, template] = {"region_id": key, "template_id": template,
                                             "source_lines": sorted(positions), "reason": str(error)}
                continue
            references.pop((key, template), None)
            locations.setdefault(template, []).append({"region_id": key, "source_lines": sorted(positions)})
    rules = [item for item in observed.get("executable_rules", []) if item["source_lines"]
             and set(item["source_lines"]) <= lines]
    for item in rules:
        locations.setdefault(item["id"], []).append({"corpus_id": item["corpus_id"], "source_lines": item["source_lines"]})
    assets = read_json(DEFAULT_BLOCKS / "index.json")["templates"]
    reusable = [{**candidate_contract(item), "source_matches": sorted(locations[item["id"]], key=lambda hit: hit["source_lines"]),
                 "assembly": (DEFAULT_BLOCKS / item["file"]).read_text(encoding="utf-8")}
                for item in assets if item["id"] in locations]
    forms = {form["source_form"]: form for lookup in observed.get("mappings", []) for form in lookup["forms"]}
    mapping_references = [{"line": line, **forms[text]} for line in sorted(lines)
                          if (text := observed["instructions"].get(str(line))) in forms]
    return {"reusable_blocks": reusable, "executable_mappings": rules,
            "mapping_references": mapping_references, "block_references": [references[key] for key in sorted(references)],
            "block_binding_contract": binding_contract()}


def region_candidates(function):
    """Collect discovered paths before filtering them by actual target ISA."""
    from plan9_candidate import WRAPPERS

    rows = {regional_key(item): item for item in automatic_opportunities(function)}
    reviewed = {(match["region_id"], variant["template_id"])
                for match in (function.get("match") or {}).get("regions", []) if match.get("status") == "matched"
                for family in match["families"] for variant in family["variants"]
                if variant.get("status") == "candidate" and variant["template_id"] in WRAPPERS}
    declarations = sorted(function.get("sve_regions", []), key=lambda item: not bool(item.get("template_id")))
    for item in declarations:
        if item.get("contract_status") == "pending":
            continue
        region, template = regional_key(item)
        prerequisites = item.get("prerequisites", [])
        if "project_go_version_too_old" in prerequisites:
            template = None
        if not template and any(key[0] == region and key[1] for key in rows):
            continue
        action = "review_host_and_generate" if template else "model_generate"
        key = region, template
        if key in rows:
            # Keep the CFG's direct generation route together with the persistent source range.
            rows[key] = {**item, **rows[key]}
        else:
            rows[key] = {"generation_route": "compose", "next_action": action, **item,
                         "function_id": function["id"], "isa": "sve", "template_id": template}
        if key in reviewed:
            rows[key].update(generation_route="candidate", next_action="candidate")
        if template:
            rows.pop((region, None), None)
    # Containment is independent of adoption. A child covers only its own work.
    for loop in function.get("loop_candidates", []):
        inner_ids = {item["region_id"] for item in loop["children"]}
        for child in loop["children"]:
            key = regional_key(child)
            if not any(region == key[0] for region, _ in rows):
                rows[key] = {**child, "scope": "loop_block", "function_id": function["id"],
                             "isa": child.get("isa", "scalar"), "generation_route": "compose", "next_action": "model_generate"}
        lines = set(loop["source_lines"])
        vector = loop.get("requires_sve") or any(
            item.get("isa") == "sve" and (item["region_id"] in inner_ids or
                bool(item.get("source_lines")) and set(item["source_lines"]) <= lines)
            for item in rows.values() if item.get("scope") != "complete_loop")
        templates = loop.get("matched_templates", [])
        variants = [(item["id"], isa_for_features(item["features"]), item["features"]) for item in templates]
        # A scalar template cannot discharge the contained vector direction.
        if not variants or vector and all(isa != "sve" for _, isa, _ in variants):
            variants.append((None, "sve" if vector else "scalar", ["sve"] if vector else []))
        for template, isa, required in variants:
            rows[(loop["region_id"], template)] = {
                **loop, "function_id": function["id"], "isa": isa, "required_features": required, "template_id": template,
                "generation_route": "instantiate" if template else "compose",
                "next_action": "instantiate" if template else "model_generate",
            }
    if function.get("business_entries"):
        # A separately scheduled loop or a different ISA/contract keeps its own trial.
        local = {child["region_id"] for loop in function.get("loop_candidates", []) for child in loop["children"]}
        whole = [item for item in rows.values() if item.get("scope") == "whole_function"
                 and item.get("contract_status") == "matched"]
        for key, region in list(rows.items()):
            if (key[1] or key[0] in local or region.get("scope") in {"loop_block", "complete_loop"}
                    or not region.get("source_lines")):
                continue
            lines = set(region["source_lines"])
            for exact in whole:
                covered = set(exact["source_lines"])
                if exact.get("isa") != region.get("isa") or isa_eligibility(function, exact) != "supported":
                    continue
                if lines == covered or (key[0] in exact.get("covered_regions", []) and lines <= covered):
                    exact.setdefault("satisfied_regions", []).append(key[0])
                    del rows[key]
                    break
    yield from rows.values()


def isa_for_features(features):
    if "sve" in features:
        return "sve"
    return "neon" if "asimd" in features else "scalar"


def isa_eligibility(function, region):
    from plan9_region_match import ISA_FEATURE

    feature = ISA_FEATURE[region.get("isa", "sve")]
    required = set(region.get("required_features", []))
    if feature:
        required.add(feature)
    if not required:
        return "supported"
    context = function.get("context") or {}
    available = context.get("features")
    # Early handoffs kept only the matcher's target-qualified candidates. An
    # unqualified discovery in a newer inspection has no such evidence.
    if "context" not in function and available is None:
        handoff = (function.get("automatic_regions") or {}).get("stage4_handoff", {})
        for group in handoff.get("functions", []):
            if (group.get("function_id") == function["id"] and "sve_execution" not in group
                    and any(item["representative_region_id"] == region.get("region_id")
                            and item["template_id"] == region.get("template_id") for item in group.get("sve_candidates", []))):
                return "supported"
    if available is None or context.get("target_features_known") is False:
        return "unknown"
    build = context.get("build_context") or {}
    unresolved = build.get("unknown_features", [])
    missing = required.difference(available)
    if "unsupported_features" in build:
        if missing.intersection(build["unsupported_features"]):
            return "unsupported"
        return "unknown" if missing else "supported"
    if missing.difference(unresolved):
        return "unsupported"
    return "unknown" if missing else "supported"


def opportunities(function):
    return (row for row in region_candidates(function) if isa_eligibility(function, row) == "supported")


def eligibility_reviews(function):
    from plan9_region_match import ISA_FEATURE
    from itertools import chain

    pending = (dict(item, function_id=function["id"], isa="sve") for item in function.get("sve_regions", [])
               if item.get("contract_status") == "pending")
    for row in chain(region_candidates(function), pending):
        state = isa_eligibility(function, row)
        if state == "supported":
            continue
        required = row.get("required_features") or [ISA_FEATURE[row.get("isa", "sve")]]
        unknown = state == "unknown"
        context = function.get("context", {})
        build = context.get("build_context", {})
        unavailable = (set(required).intersection(build["unsupported_features"]) if "unsupported_features" in build
                       else set(required) - set(context.get("features") or []) - set(build.get("unknown_features", [])))
        yield {key: row.get(key) for key in ("function_id", "region_id", "template_id", "isa")} | {
            "required_features": required, "status": "target_features_unknown" if unknown else "inapplicable",
            "next_action": "verify_target_support" if unknown else "continue_other_routes",
            "reason": "未取得目标处理器的 ISA 证据" if unknown else "目标处理器缺少 " + ", ".join(sorted(unavailable))}


def checked_inspection(workspace, reference, active, plan, lineage):
    from plan9_resources import catalog_identity, declared_sve_regions
    from plan9_tasks import planned_features, task_contract

    contents = read_json(verify_ref(workspace, reference))
    original = contents.get("task_plan")
    if contents.get("schema_version") != 1 or original not in lineage or contents.get("base_commit") != plan["base_commit"]:
        raise WorkspaceError("Regional review needs an inspection from the active task plan lineage")
    if contents["catalog"] != catalog_identity():
        raise WorkspaceError("Refresh the regional inspection under the current resource catalog")
    task_id = contents["task_id"]
    task = next((task for task in plan["tasks"] if task["id"] == task_id), None)
    if task is None or not {item["id"] for item in contents["functions"]} <= set(task["functions"]):
        raise WorkspaceError("Regional inspection includes a function outside its current task")
    features = planned_features(workspace, plan)
    if contents.get("runtime_context") != plan.get("runtime_context"):
        raise WorkspaceError("Refresh the inspection for the active target and model runtime")
    if features is not None and set(contents["features"]) != set(features):
        raise WorkspaceError("Regional inspection omitted planned target features")
    if original != active:
        prior = read_json(verify_ref(workspace, original))
        if task_contract(workspace, prior, task_id) != task_contract(workspace, plan, task_id):
            raise WorkspaceError("Refresh the regional inspection after changing the task contract")
    sources = {item["id"]: item for item in plan["functions"]}
    result = {}
    for item in contents["functions"]:
        if plan.get("runtime_context"):
            ctx = item.get("context") or {}
            build = ctx.get("build_context") or {}
            if (ctx.get("target_features_known") is not True or ctx.get("features") != features or
                    any(build.get(field) != plan["build_context"].get(field)
                        for field in ("features", "unknown_features", "unsupported_features"))):
                raise WorkspaceError("A source inspection lost its measured hardware capability evidence")
        name = item["id"]
        sealed = sources[name].get("loop_candidates", [])
        inspected = [{k: value for k, value in entry.items() if k not in
                      {"matched_templates", "template_search", "requires_sve"}}
                     for entry in item.get("loop_candidates", [])]
        if inspected != sealed:
            raise WorkspaceError("Refresh the inspection to retain every sealed complete loop and its local blocks")
        known = declared_sve_regions(workspace, plan["base_commit"], sources[name])
        persistent = [entry for entry in item.get("sve_regions", []) if entry.get("contract_status") != "pending"]
        regions = {regional_key(entry): entry for entry in [*persistent, *known]}
        result[name] = {**item, "sve_regions": list(regions.values())}
    return result


def worklist(workspace, path):
    """Re-enter Stage 4 from the saved inspection, including after whole-kernel fallback."""
    from plan9_tasks import active_plan, plan_lineage

    active, plan = active_plan(workspace, required=True)
    reference = ref(workspace, path)
    functions = checked_inspection(workspace, reference, active, plan, plan_lineage(workspace, active, plan))
    rows = []
    for name, function in functions.items():
        auto = function.get("automatic_regions") or {}
        handoff = next((entry for entry in auto.get("stage4_handoff", {}).get("functions", [])
                        if entry["function_id"] == name), {})
        rows.append({"function_id": name, "candidates": list(opportunities(function)),
                     "review": [*handoff.get("region_review", []), *eligibility_reviews(function),
                                *(item for item in function.get("sve_regions", []) if item.get("contract_status") == "pending"
                                  and isa_eligibility(function, item) == "supported")],
                     "missing": handoff.get("missing", [])})
    return {"inspection": reference, "next_stage": 4, "functions": rows}


def check_plan(spec, functions, generation, observations):
    """Give the local alternative an identity even before any code exists."""
    region = spec.get("regional_sve")
    if region is None:
        if generation["mode"] == "instantiate" and any(
                item.get("scope") == "whole_function" and item["template_id"] == generation.get("template_id")
                for observation in observations.values() for item in opportunities(observation)):
            raise WorkspaceError("Bind the confirmed whole-function SVE template to its regional_sve identity and business entry")
        return None
    function = region.get("function_id")
    region_id = region.get("region_id")
    template = region.get("template_id")
    if (function not in observations or not isinstance(region_id, str) or not region_id.strip()
            or not isinstance(region.get("entry"), str) or not region["entry"].strip()
            or (template is not None and (not isinstance(template, str) or not template.strip()))):
        raise WorkspaceError("A regional SVE plan needs its source function, region and business entry")
    observation = observations[function]
    auto = list(opportunities(observation))
    reviewed = {item["region_id"] for item in (observation.get("match") or {}).get("regions", [])}
    detected = {regional_key(item) for item in auto}
    model_alternative = not template and generation["mode"] == "compose" and any(key[0] == region_id for key in detected)
    if regional_key(region) not in detected and region_id not in reviewed and not model_alternative:
        raise WorkspaceError("A regional SVE plan needs its exact automatic representative or a reviewed region")
    mode = generation["mode"]
    scheduled = next((item for item in auto if regional_key(item) == regional_key(region)), None)
    if scheduled is None and not model_alternative and isa_eligibility(observation, {"isa": "sve"}) != "supported":
        raise WorkspaceError("Regional generation requires confirmed target ISA support")
    loop_scope = scheduled and scheduled.get("scope") in {"complete_loop", "loop_block"}
    whole = [item for item in auto if item["region_id"] == region_id and (
        item.get("scope") == "whole_function" or item.get("scope") == "complete_loop"
        and template and item.get("template_id") == template)]
    alternative = generation.get("template_rejection") is not None
    if alternative and (not scheduled or not template or generation["mode"] != "compose"):
        raise WorkspaceError("Use a model alternative only for the same inspected template opportunity")
    if whole and not alternative:
        if mode != "instantiate" or template != generation.get("template_id") or not any(
                item["template_id"] == template for item in whole):
            raise WorkspaceError("Instantiate the exact confirmed whole-function SVE template for its source")
        if loop_scope and not any(entry.get("region_id") == region_id and entry["id"] == template
                                  and entry["status"] == "use" for item in functions if item["id"] == function
                                  for entry in item["resources"]["templates"]):
            raise WorkspaceError("Instantiate the template reviewed for these complete loop blocks")
    elif mode == "instantiate":
        raise WorkspaceError("A whole-function instantiation cannot replace a regional SVE candidate")
    if mode == "candidate" and (generation.get("source_function") != function or generation.get("region") != region_id):
        raise WorkspaceError("Candidate generator and regional SVE plan identify different regions")
    if mode in {"candidate", "compose"}:
        planned = next(item for item in functions if item["id"] == function)
        applied = {item["id"] for item in planned["resources"]["blocks"]
                   if item["status"] == "use" and item.get("region_id") == region_id}
        if template and template not in applied and not alternative:
            raise WorkspaceError("Adopt the sealed regional template in its own source range")
    identity = {key: region[key] for key in ("function_id", "region_id", "template_id", "entry") if key in region}
    if scheduled:
        if "context" in observation or loop_scope:
            identity["isa"] = scheduled["isa"]
        if loop_scope:
            identity["scope"] = scheduled["scope"]
    return identity


def integration_for(region, entries):
    return next((item for item in entries if item["function_id"] == region["function_id"] and
                 ((item.get("first_entry_receipt") and item.get("business_entry") == region["entry"])
                  or region["entry"] == item["target"]["symbol"]
                  or region["entry"].endswith("." + item["target"]["symbol"]))), None)


def generation_context(record):
    return record["parent_tree"], record["toolchain"], record["features"]


def inspected_contexts(workspace, jobs):
    references = {row["inspection"]["sha256"]: row["inspection"] for row in jobs}
    return {key: generation_context(read_json(verify_ref(workspace, value))) for key, value in references.items()}


def matches_region(job, saved):
    region = saved["regional_sve"]
    return (job["task_id"] == saved["task_id"] and job["function_id"] == region["function_id"]
            and job["region_id"] == region["region_id"]
            and (job["template_id"] == region.get("template_id") or job["scope"] not in ("whole_function", "complete_loop")
                 and region.get("template_id") is None and saved["generation"]["mode"] == "compose"
                 and (not job.get("business_entry") or job.get("model_request"))))


def handoff_rows(workspace, plan, execution):
    from plan9_first_entry import planned_entries

    regional_functions = set()
    waiting, planned = {}, set()
    for job in execution["jobs"]:
        task, function = job["task_id"], job["function_id"]
        regional_functions.add((task, function))
        common = {key: job[key] for key in ("task_id", "function_id", "region_id", "template_id", "inspection", "scope")}
        common.update({key: job[key] for key in ("isa", "model_request", "sve_guidance", "sve_specialist", "satisfied_regions",
                                                 "resource_plan", "candidate_id", "revision", "emitted_resources")
                       if key in job})
        common.update(status="pending", attempt=job["receipt"], generation=job["status"],
                      next_action="integrate_and_run_first_entry" if job["status"] == "generated"
                      else "repair_and_regenerate")
        entries = planned_entries(plan, task, function)
        if not entries:
            yield common
            continue
        owner = None
        if job.get("resource_plan"):
            frozen = read_json(verify_ref(workspace, job["resource_plan"]))
            owner = frozen["regional_sve"]["entry"]
            if owner not in {entry["entry"] for entry in entries}:
                raise WorkspaceError("The scheduled candidate does not belong to a planned business entry")
        for entry in entries:
            slot = task, function, job["region_id"], job["template_id"], entry["entry"]
            if owner is None or owner == entry["entry"]:
                planned.add(slot)
                yield {**common, "business_entry": entry}
            elif slot not in waiting:
                waiting[slot] = {key: common[key] for key in ("task_id", "function_id", "region_id", "template_id",
                                                               "inspection", "scope", "isa") if key in common}
                waiting[slot].update(business_entry=entry, status="pending", generation="awaiting_resource_plan",
                                     next_action="freeze_resource_plan")
    yield from (row for slot, row in waiting.items() if slot not in planned)
    for task in plan["tasks"]:
        for entry in task.get("business_entries", []):
            for function in entry["functions"]:
                if (task["id"], function) not in regional_functions:
                    yield {"task_id": task["id"], "function_id": function, "scope": "business_function",
                           "business_entry": {key: entry[key] for key in ("entry", "file", "symbol")},
                           "status": "pending", "next_action": "integrate_and_run_first_entry"}


def matches_trial(row, saved, contexts):
    if row.get("resource_plan") and (row.get("candidate_id"), row.get("revision")) != (
            saved["candidate_id"], saved["revision"]):
        return False
    entry = row.get("business_entry")
    region = saved.get("regional_sve")
    if entry:
        first = saved.get("first_entry") or {}
        if ((first.get("file"), first.get("symbol")) != (entry["file"], entry["symbol"])
                or region and region["entry"] != entry["entry"]):
            return False
    if row["scope"] == "business_function":
        return (not region and row["task_id"] == saved["task_id"]
                and any(item["id"] == row["function_id"] for item in saved["functions"]))
    return (region and row["generation"] == "generated" and matches_region(row, saved)
            and contexts[row["inspection"]["sha256"]] == generation_context(saved))


def loop_comparison(workspace, job, jobs, archive_ref, archive, saved, entry, *, execute, retry):
    """Bind a measured public comparison to this outer attempt, its inner work and result tree."""
    from plan9_comparison_plan import prepare_comparison
    from plan9_loop_compare import load, run_prepared, validate
    from plan9_resources import verify_loop_generation
    from plan9_sve_execution import read_attempt

    attempt = read_attempt(workspace, job["attempt"])
    outer = job["scope"] == "complete_loop"
    task_plan = read_json(verify_ref(workspace, saved["task_plan"]))
    strict = bool(task_plan.get("runtime_context"))
    if outer:
        verify_loop_generation(workspace, attempt, archive, saved)
    loop = read_json(verify_ref(workspace, attempt["job"]))["region"]
    children = {child["region_id"]: child for child in loop.get("children", [])} if outer else {job["region_id"]: loop}
    if strict and outer and not children:
        raise WorkspaceError("Review a real local alternative in the CFG before the required original/local/whole trial")
    folder = verify_ref(workspace, archive_ref).parent / "loop-comparisons" / job["attempt"]["sha256"]
    spec_path = folder / "spec.json"
    archived_inputs = {item["sha256"] for item in saved["inputs"]}
    if execute and strict and not spec_path.exists():
        owner = next(task for task in task_plan["tasks"] if task["id"] == job["task_id"])
        prepare_comparison(workspace, job, jobs, archive_ref, archive, saved, loop, folder, owner)
    prepared = ref(workspace, spec_path) if spec_path.is_file() else None

    def binding(spec):
        local = set(spec["local_region_ids"])
        if ((spec.get("trial_kind", "complete_loop") == "complete_loop") != outer
                or bool(local) != bool(children) or not local <= children.keys()
                or spec["test"] not in entry["differential_tests"]
                or strict and spec["test"] != saved["first_entry"]["test"]):
            raise WorkspaceError("Use the archived first-entry differential and a scheduled local alternative")
        inputs = [spec["input"], *(overlay["source"] for overlay in spec.get("overlays", []))]
        if "activity_input" in spec:
            inputs.append(spec["activity_input"])
        if any(item["sha256"] not in archived_inputs for item in inputs):
            raise WorkspaceError("Freeze the comparison workload and differential overlays in the resource plan")
        if strict and spec.get("overlays", []) != saved["first_entry"]["overlays"]:
            raise WorkspaceError("Use the same independent writable fixtures and test sources as the entry differential")
        local_lines = {line for child in local for line in children[child].get("source_lines", [])}
        all_effects = {f"{item['block']}:{item['line']}:{item['kind']}" for item in loop.get("effects", [])}
        exclusive = {f"{item['block']}:{item['line']}:{item['kind']}" for item in loop.get("effects", [])
                     if item["line"] not in local_lines}
        effects = (all_effects if strict else exclusive) if outer else set()
        if strict and outer and (set(spec["effects"]) != effects or set(spec.get("outer_effects", [])) != exclusive):
            raise WorkspaceError("Verify every frozen loop effect and distinguish the outer commit before returning")
        local_jobs = [item for item in jobs if item["function_id"] == job["function_id"]
                      and item["region_id"] in local and item["status"] == "generated"]
        if not outer:
            local_jobs = [item for item in local_jobs if item["receipt"] == job["attempt"]]
        if {item["region_id"] for item in local_jobs} != local:
            raise WorkspaceError("Generate the measured local alternatives for the current parent")
        if strict and outer:
            archives = spec.get("local_archives", {})
            if set(archives) != local:
                raise WorkspaceError("Bind each measured local alternative to its generation archive")
            selected = []
            for region_id, reference in archives.items():
                case = read_json(verify_ref(workspace, reference))
                receipt = case["resources"]["generation_attempt"]
                chosen = [row for row in local_jobs if row["region_id"] == region_id and row["receipt"] == receipt]
                if len(chosen) != 1:
                    raise WorkspaceError("The measured local archive differs from the scheduled generation")
                selected.extend(chosen)
            local_jobs = selected
        required = {}
        for isa in ("sve", "neon"):
            modes = set()
            if any(item.get("isa", "sve") == isa for item in local_jobs):
                modes.add("local")
            if outer and loop.get("isa", "scalar") == isa:
                modes.add("whole")
            required["require_" + isa] = modes
        expected = {"function_id": job["function_id"], "region_id": job["region_id"],
                    "result_tree": archive["result_tree"], "entry": saved["regional_sve"]["entry"]}
        if (any(spec[key] != value for key, value in expected.items()) or spec.get("attempt") != job["attempt"]
                or spec.get("archive") != archive_ref or not set(spec["effects"]) <= effects
                or any(not modes.issubset(spec.get(field, [])) for field, modes in required.items())):
            raise WorkspaceError("Bind the comparison to this generated outer implementation and its exclusive effects")
        return dict(**expected, child_ids=local, effect_ids=effects, **required, goarch="arm64",
                    attempt=job["attempt"], go_sha256=saved["toolchain"]["binary_sha256"], archive_ref=archive_ref)

    def measured(receipt_ref):
        spec_ref = read_json(verify_ref(workspace, receipt_ref))["spec"]
        if prepared and spec_ref["sha256"] != prepared["sha256"]:
            raise WorkspaceError("The workload or comparison specification changed")
        validate(workspace, receipt_ref, **binding(load(workspace, spec_ref)))
        return receipt_ref

    errors = []
    for path in sorted(folder.glob("*/receipt.json")):
        try:
            return measured(ref(workspace, path))
        except (KeyError, OSError, TypeError, ValueError) as exc:
            errors.append(str(exc))
    if prepared and execute:
        binding(load(workspace, prepared))
        result = run_prepared(workspace, folder, spec_path, saved["toolchain"]["path"], retry=retry)
        return measured(result["receipt"])
    if errors:
        raise WorkspaceError("; ".join(errors))
    raise WorkspaceError(f"Prepare {workspace.relative(spec_path)} and resume the active Stage 4 check")


def stage4_integration(workspace, active, plan, execution, *, run_comparisons=False, retry=False, fallbacks=None):
    """Match each executed opportunity to a replayable, differentially exercised project entry."""
    from plan9_patch_gate import candidate_patch
    from plan9_resources import verify_archive, verify_regional_generation
    from plan9_sve_execution import read_attempt
    from plan9_tasks import plan_lineage, task_contract

    lineage = plan_lineage(workspace, active, plan)
    rows = list(handoff_rows(workspace, plan, execution))

    pending_measurements = []
    local_comparisons = {}
    public_catalog = None
    public_proofs = {}
    observed_initializations = set()

    def production(row, archive, reference, passed, entry):
        nonlocal public_catalog
        if not plan.get("runtime_context"):
            return True
        from plan9_public_dispatch import dispatch_key, find_dispatch, receipt_catalog

        implementation_entry = {k: entry["target"][k] for k in ("file", "symbol")}
        key = dispatch_key(archive["resources"]["plan"], archive["result_tree"], row["function_id"], implementation_entry)
        if public_catalog is None:
            public_catalog = receipt_catalog(workspace)
        if key not in public_proofs:
            try:
                proof = find_dispatch(workspace, public_catalog, archive["resources"]["plan"], archive["result_tree"],
                                      row["function_id"], implementation_entry)
                public_proofs[key] = (proof, None)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                public_proofs[key] = (None, str(exc))
        proof, error = public_proofs[key]
        if proof:
            return proof
        if row["status"] == "pending":
            row.update(next_action="prove_public_dispatch", archive=reference, result_tree=archive["result_tree"],
                       resource_plan=archive["resources"]["plan"], first_entry_receipt=passed, error=error,
                       production_entry=implementation_entry)
        return False

    def integrated(row, archive, reference, passed, public):
        row.pop("error", None)
        row.pop("next_action", None)
        row.pop("production_entry", None)
        if isinstance(public, dict):
            row["production_dispatch"] = public
        row.update(status="integrated", archive=reference, first_entry_receipt=passed, result_tree=archive["result_tree"])
        if row.get("business_entry"):
            row.setdefault("verified_candidates", []).append({
                "candidate_id": archive["candidate_id"], "revision": archive["revision"],
                "archive": reference, "first_entry_receipt": passed, "result_tree": archive["result_tree"]})

    if rows:
        contexts = inspected_contexts(workspace, execution["jobs"])
        for path in sorted(workspace.path("asm_graph/resource-plans").glob("*/*.json")):
            saved = read_json(workspace.path(path))
            if saved.get("task_plan") not in lineage:
                continue
            plan_ref = ref(workspace, path)
            matches = [row for row in rows if (not row.get("resource_plan") or row["resource_plan"] == plan_ref)
                       and matches_trial(row, saved, contexts)]
            if not matches:
                continue
            if saved["task_plan"] != active:
                prior = read_json(verify_ref(workspace, saved["task_plan"]))
                if task_contract(workspace, prior, saved["task_id"]) != task_contract(workspace, plan, saved["task_id"]):
                    continue
            replay = workspace.path("reports/plan9-candidates") / path.parent.name / path.stem / "replay.json"
            if not replay.is_file():
                continue
            try:
                reference = ref(workspace, replay)
                _, archive = candidate_patch(workspace, reference, plan["base_commit"])
                if archive["resources"]["plan"] != ref(workspace, path):
                    raise WorkspaceError("Replay archive identifies a different regional resource plan")
                checked = verify_archive(workspace, archive, current=True)
                use = read_json(verify_ref(workspace, archive["resources"]["use"]))
                first = checked.get("first_entry") or {}
                region = saved.get("regional_sve") or {"function_id": matches[0]["function_id"], "entry": first.get("symbol")}
                entry = integration_for(region, use.get("entries", []))
                if (not entry or (first.get("file"), first.get("symbol")) !=
                        (entry["target"]["file"], entry["target"]["symbol"])
                        or first.get("test") not in entry["differential_tests"]):
                    raise WorkspaceError("Run the differential through this candidate's archived production Go entry")
                passed = archive["resources"]["first_entry_receipt"]
            except (KeyError, OSError, TypeError, ValueError) as exc:
                for row in matches:
                    if row["status"] == "pending":
                        row.update(next_action="repair_regional_archive", archive=ref(workspace, replay), error=str(exc))
                continue
            for row in matches:
                public = production(row, archive, reference, passed, entry)
                try:
                    if plan.get("runtime_context") and row["scope"] != "business_function" and not row.get("business_entry"):
                        raise WorkspaceError("A runtime-bound opportunity must belong to a real production entry")
                    if row["scope"] == "complete_loop":
                        row["comparison"] = loop_comparison(workspace, row, execution["jobs"], reference, archive,
                                                            saved, entry, execute=run_comparisons and bool(public), retry=retry)
                        if plan.get("runtime_context"):
                            trial = read_json(verify_ref(workspace, row["comparison"]))
                            spec = read_json(verify_ref(workspace, trial["spec"]))
                            for local in spec.get("local_archives", {}).values():
                                local_comparisons[local["sha256"], archive["result_tree"], spec["entry"]] = row["comparison"]
                    elif row.get("business_entry") and row.get("attempt"):
                        verify_regional_generation(workspace, read_attempt(workspace, row["attempt"]), archive, saved, use)
                        if plan.get("runtime_context") and row.get("isa") == "sve":
                            pending_measurements.append((row, reference, archive, passed, saved, entry, public))
                            continue
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    if public and row["status"] == "pending":
                        action = "run_loop_comparison" if row["scope"] == "complete_loop" else "replay_scheduled_region"
                        row.update(next_action=action, archive=reference, error=str(exc))
                    continue
                if public:
                    integrated(row, archive, reference, passed, public)
                    if (row["scope"] == "business_function" and saved.get("initialization")
                            and saved["initialization"] in plan.get("business_entry_review", [])):
                        observed_initializations.add((row["task_id"], row["function_id"], row["business_entry"]["entry"]))
    for row, reference, archive, passed, saved, entry, public in pending_measurements:
        try:
            key = reference["sha256"], archive["result_tree"], saved["regional_sve"]["entry"]
            row["comparison"] = local_comparisons.get(key) or loop_comparison(
                workspace, row, execution["jobs"], reference, archive, saved, entry, execute=run_comparisons and bool(public), retry=retry)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            if public:
                row.update(next_action="measure_region_at_real_entry", archive=reference, error=str(exc))
            continue
        if public:
            integrated(row, archive, reference, passed, public)
    # Retained Go can satisfy a business entry. Keep each regional trial and review independently open.
    open_entries = [row for row in rows if row["scope"] == "business_function" and row["status"] == "pending"
                    and row.get("next_action") != "prove_public_dispatch"]
    if open_entries and not plan.get("full_assembly"):
        from plan9_first_entry import fallback_root, verified_fallback
        if fallbacks is None:
            fallbacks = []
            for path in sorted(fallback_root(workspace, active).glob("trial-*/evidence/first-entry.json")):
                receipt = ref(workspace, path)
                try:
                    saved = verified_fallback(workspace, active, plan, receipt)
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    # An obsolete trial remains in history and cannot satisfy a pending entry.
                    continue
                fallbacks.append((saved, receipt))
        for saved, receipt in fallbacks:
            for row in open_entries:
                if (row["task_id"], row["function_id"], row["business_entry"]["entry"]) == (
                        saved["task_id"], saved["spec"]["function_id"], saved["spec"]["entry"]):
                    tree = read_json(verify_ref(workspace, receipt))["result_tree"]
                    row.update(status="integrated", route="pure_go", first_entry_receipt=receipt,
                               result_tree=tree, fallback_decision=saved["fallback_authorization"]["id"])
                    row.pop("next_action", None)
    errors = execution["errors"]
    reviews = [row for row in execution["reviews"] if row.get("status") != "inapplicable"]
    authorized_fallbacks = {(row["task_id"], row["function_id"], row["business_entry"]["entry"])
                            for row in rows if row.get("route") == "pure_go" and row["status"] == "integrated"}
    for review in plan.get("business_entry_review", []):
        key = (review.get("task_id"), review.get("function_id"), review.get("entry"))
        if review.get("next_action") == "plan_initialization_and_public_cache_consumption" and (
                key in authorized_fallbacks or key in observed_initializations):
            continue
        reviews.append({"template_id": None, **review})
    ready = not errors and not reviews and all(row["status"] == "integrated" for row in rows)
    return {"status": "ready" if ready else "pending", "jobs": rows, "errors": errors, "reviews": reviews}


def check_delivery_context(workspace, jobs, report):
    """Keep selection and rejected-candidate measurements on the currently inspected source and build."""
    jobs = [job for job in jobs if job.get("scope") != "business_function"]
    if not jobs and not report.get("regional_sve"):
        return
    contexts = inspected_contexts(workspace, jobs)
    plans = {(row["candidate_id"], row["revision"]): row["plan"] for row in report["candidates"]}
    for row in report["regional_sve"]:
        if row["status"] not in {"selected", "tested_not_selected"}:
            continue
        saved = read_json(verify_ref(workspace, plans[row["candidate_id"], row["revision"]]))
        matches = [job for job in jobs if matches_region(job, saved) and (not job.get("business_entry")
                   or job["business_entry"]["entry"] == saved["regional_sve"]["entry"] and any(
                       (item["candidate_id"], item["revision"]) == (row["candidate_id"], row["revision"])
                       for item in job.get("verified_candidates", [])))]
        if not matches or any(contexts[job["inspection"]["sha256"]] != generation_context(saved) for job in matches):
            raise WorkspaceError("Select or measure the regional SVE revision for the currently inspected tree and toolchain")


def outcome(workspace, region, archive, row, excluded, coverage):
    """Resolve one implementation revision against the correct evidence type."""
    identity = {"candidate_id": row["candidate_id"], "revision": row["revision"], "entry": region["entry"]}
    status = excluded["status"] if excluded else "selected"
    if status in {"not_generated", "generation_failed"}:
        return {**identity, "status": status, "next_stage": 4, "reason": excluded["reason"],
                **({"evidence": row["failure"]} if row.get("failure") else {})}
    integration = integration_for(region, row["entries"])
    if status == "selected":
        final = next(item for item in coverage if item["function_id"] == region["function_id"])
        live = any(item["role"] == "entry" and
                   (item["candidate_id"], item["revision"]) == (row["candidate_id"], row["revision"])
                   for item in final["targets"])
        invalid = any(issue["code"] in {"target_not_in_final_tree", "unverified_entry", "missing_entry"}
                      and (issue.get("candidate_id"), issue.get("revision")) == (row["candidate_id"], row["revision"])
                      for issue in final["issues"])
        if integration and live and not invalid:
            return {**identity, "status": "selected", "entry_target": integration["target"]}
        return {**identity, "status": "unverified", "next_stage": 4,
                "reason": "缺少已核对的最终 Go 业务入口或区域落点"}
    if status == "tested_not_selected":
        from plan9_verify import validate_regional_measurement

        if not archive or not integration:
            raise WorkspaceError("Measured regional candidate lacks its archived Go entry and dispatch tests")
        evidence = excluded.get("evidence")
        if not evidence:
            raise WorkspaceError("Measured regional candidate requires same-entry comparison evidence")
        validate_regional_measurement(workspace, evidence, archive, {**region, "integration": integration})
        return {**identity, "status": status, "reason": excluded["reason"], "evidence": evidence}
    return {**identity, "status": "unmeasured" if status == "unverified" else status,
            "next_stage": 5 if integration else 4, "reason": excluded["reason"]}


def delivery_review(workspace, selection, active, plan, lineage, scope, candidate_rows, coverage):
    """Reconcile planned opportunities separately from final source coverage."""
    from plan9_resources import declared_sve_regions

    reviews = selection.get("vector_reviews", [])
    if not isinstance(reviews, list):
        raise WorkspaceError("Expected an array of vector reviews")
    supplied, inspected = {}, {}
    for review in reviews:
        function = review["function_id"]
        if function not in scope or function in supplied or not isinstance(review.get("regions"), list):
            raise WorkspaceError("Vector review must identify one scheduled function and its regions")
        reference = review["inspection"]
        key = reference["path"], reference["sha256"]
        if key not in inspected:
            inspected[key] = checked_inspection(workspace, reference, active, plan, lineage)
        if function not in inspected[key]:
            raise WorkspaceError("Vector review function is absent from its inspection")
        supplied[function] = (review, inspected[key][function])

    report = []
    sources = {item["id"]: item for item in plan["functions"]}
    for function in sorted(sources.keys() - scope):
        for region in declared_sve_regions(workspace, plan["base_commit"], sources[function]):
            report.append({"function_id": function, "region_id": region["region_id"], "isa": "sve",
                           "template_id": region.get("template_id"), "status": "not_generated", "next_stage": 4,
                           "next_action": "schedule", "reason": "请将已发现 SVE 路径的源函数加入任务计划"})
    for function in sorted(scope):
        if function not in supplied:
            if (plan.get("regional_review_version") or declared_sve_regions(workspace, plan["base_commit"], sources[function])
                    or any(row["function_id"] == function for _, _, row, _ in candidate_rows.values())):
                report.append({"function_id": function, "status": "review_missing", "next_stage": 4,
                               "reason": "缺少该函数的局部 SVE 复查记录"})
            continue
        review, observation = supplied[function]
        found = {regional_key(item): item for item in opportunities(observation)}
        eligibility = list(eligibility_reviews(observation))
        for row in eligibility:
            unknown = row["status"] == "target_features_unknown"
            report.append({**row, "inspection": review["inspection"],
                           "status": "review_missing" if unknown else "not_applicable",
                           **({"next_stage": 4} if unknown else {})})
        pending = [item for item in observation.get("sve_regions", []) if item.get("contract_status") == "pending"
                   and isa_eligibility(observation, item) == "supported"]
        for item in pending:
            report.append({"function_id": function, "region_id": item["region_id"], "isa": "sve",
                           "template_id": item["template_id"], "status": "review_missing", "next_stage": 4,
                           "next_action": "review_template_contract", "inspection": review["inspection"],
                           "reason": "请在源语义记录中核对整函数 SVE 模板的签名、边界和副作用"})
        names = [entry["entry"] for entry in observation.get("business_entries", [])]
        decisions = {entry: [] for entry in names or [None]}
        for item in review["regions"]:
            if any(row["region_id"] == item.get("region_id") and row["status"] == "target_features_unknown"
                   and row.get("template_id") == item.get("template_id") for row in eligibility
                   if item.get("status") == "not_applicable"):
                raise WorkspaceError("Verify the unknown target ISA before declaring this region inapplicable")
            entry = item.get("entry") if names else None
            if names and not entry:
                archived = candidate_rows.get((item.get("candidate_id"), item.get("revision")))
                if archived:
                    entry = archived[0]["regional_sve"]["entry"]
                elif len(names) == 1:
                    entry = names[0]
            if entry not in decisions:
                raise WorkspaceError("Identify the planned business entry of each regional disposition")
            decisions[entry].append(item)
        for entry, items in decisions.items():
            relevant = {pair: record for pair, record in candidate_rows.items() if not entry
                        or record[0]["regional_sve"]["entry"] == entry}
            report.extend(review_entry_regions(workspace, function, review, found, pending or eligibility,
                                               relevant, coverage, entry, items))
    return report


def review_entry_regions(workspace, function, review, found, pending, candidate_rows, coverage, entry, decisions_for_entry):
    from plan9_resources import require_reason

    report = []
    entry_identity = {"entry": entry} if entry else {}
    required = set(found)
    required.update(regional_key(resource["regional_sve"]) for resource, _, row, _ in candidate_rows.values()
                    if row["function_id"] == function)
    decisions = {}
    for item in decisions_for_entry:
        key = regional_key(item)
        if not isinstance(key[0], str) or not key[0].strip() or key in decisions:
            raise WorkspaceError("Regional dispositions must use distinct region and template identities")
        decisions[key] = item
    # A model implementation can replace a catalog variant of the same source path.
    # Its archive and real-entry measurement below still have to name that exact region.
    for region_id, template in list(required):
        alternate = decisions.get((region_id, None), {})
        if (template and (region_id, template) not in decisions and "candidate_id" in alternate
                and found.get((region_id, template), {}).get("scope") not in {"whole_function", "complete_loop"}):
            required.discard((region_id, template))
    if not decisions and not required and not pending:
        require_reason(review)
        report.append({"function_id": function, "status": "reviewed", **entry_identity, "reason": review["reason"],
                       "inspection": review["inspection"]})
    for key in sorted(set(required) | set(decisions), key=lambda item: (item[0], item[1] or "")):
        identity = {"function_id": function, "region_id": key[0], "isa": found.get(key, {}).get("isa", "sve"),
                    "inspection": review["inspection"], "template_id": key[1], **entry_identity}
        item = decisions.get(key)
        if item is None:
            report.append({**identity, "status": "not_generated", "next_stage": 4,
                           "next_action": found.get(key, {}).get("next_action", "probe_and_generate"),
                           "reason": "已发现 SVE 路径，需生成候选并在真实入口验证"})
            continue
        if item.get("status") == "not_applicable":
            if any(region_id == key[0] for region_id, _ in required | found.keys()):
                raise WorkspaceError(f"Detected SVE path {function} / {key[0]} requires generation and testing. "
                                     "Return to Stage 4 or 5 with the recorded attempt.")
            require_reason(item)
            evidence = verify_ref(workspace, item["evidence"])
            if not evidence.stat().st_size:
                raise WorkspaceError("Regional inapplicability evidence is empty")
            report.append({**identity, "status": "not_applicable", "evidence": item["evidence"],
                           "reason": item["reason"]})
            continue
        pair = item["candidate_id"], item["revision"]
        if pair not in candidate_rows:
            raise WorkspaceError("Regional review must refer to a sealed candidate revision")
        resource, archive, row, excluded = candidate_rows[pair]
        region = resource.get("regional_sve")
        if not region or region["function_id"] != function or regional_key(region) != key or entry and region["entry"] != entry:
            raise WorkspaceError("A whole-function or unrelated candidate cannot dispose of a regional SVE candidate")
        report.append({**identity, **outcome(workspace, region, archive, row, excluded, coverage)})
    return report
