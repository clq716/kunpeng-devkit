"""Resolve each Stage 4 resource against its own registered source, entry and measured target."""
import os
from pathlib import Path
import subprocess
import tempfile

from plan9_regional import checked_inspection, opportunities
from plan9_resources import catalog_identity
from plan9_templates import Plan9Error
from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json


def frozen_observation(saved, registered, target):
    """Resolve this resource's exact registered inspection independently of a sibling's semantic repair."""
    from plan9_sve_execution import specialist_region

    reference = saved["inspection"]
    anchor = registered.get((reference["path"], reference["sha256"]))
    if anchor is None:
        return None
    if (saved["task_plan"] != anchor["task_plan"] or saved["task_id"] != anchor["task_id"]
            or saved["parent_tree"] != anchor["parent_tree"] or anchor["parent_tree"] != target["parent_tree"]
            or saved["toolchain"] != anchor["toolchain"] or anchor["toolchain"] != target["toolchain"]
            or set(anchor["features"]) != set(target["features"]) or anchor["catalog"] != target["catalog"]
            or anchor.get("runtime_context") != target.get("runtime_context")):
        return None
    source = next((s for s in anchor["functions"] if s["id"] == saved["regional_sve"]["function_id"]), None)
    if source:
        region = specialist_region(source, saved)
        if region:
            return anchor, source, region
    return None


def start(workspace, active_ref, plan, *, retry=False):
    return process(workspace, active_ref, plan, execute=True, retry=retry)


def validate_attempts(workspace, active_ref, plan):
    return process(workspace, active_ref, plan, execute=False)


def process(ws, active, plan, *, execute, retry=False, fill_missing=True, prepare_only=False):
    from plan9_sve_execution import (CurrentTargetError, MissingAttempt, candidate_sources, confirmed_targets,
                                     current_target_check, execute_plan, inspect_missing, registered_inspections,
                                     root_directory, specialist_region, template_alternative)
    from plan9_tasks import plan_lineage, require_active_plan
    from plan9_auto_plan import entry_trial_issue, entry_trials, execution_order, freeze_automatic

    require_active_plan(ws, active)
    if os.environ.get("PLAN9_SVE_MODEL_CHILD"):
        raise WorkspaceError("The source generation worker cannot run the migration workflow")
    root = root_directory(ws, active)
    if execute:
        root.mkdir(parents=True, exist_ok=True)
    errors = []

    def diagnostic(task, exc, **identity):
        if not execute:
            raise WorkspaceError(str(exc)) from exc
        log = Path(tempfile.mkdtemp(prefix="execution-error-", dir=root)) / "error.log"
        log.write_text(str(exc) + "\n", encoding="utf-8")
        errors.append({"task_id": task, **identity, "message": str(exc), "log": ref(ws, log)})

    catalog = catalog_identity()

    def registered():
        snapshots, previous = [], {}
        for reference, inspection in registered_inspections(ws, active):
            for source in inspection["functions"]:
                if source.get("semantics") or source["id"] not in previous:
                    previous[source["id"]] = source
            if inspection["catalog"] == catalog:
                snapshots.append((reference, inspection))
        return snapshots, previous

    required = candidate_sources(ws, plan)
    snapshots, previous = registered()
    if fill_missing:
        inspected = {source["id"] for _, snapshot in snapshots for source in snapshot["functions"]}
        added = False
        for task, sources in required.items():
            packages = {}
            for source in sources:
                if source["id"] not in inspected:
                    packages.setdefault(Path(source["file"]).parent, []).append(source)
            for members in packages.values():
                if not execute:
                    raise WorkspaceError("Missing automatic Stage 4 SVE inspection for " + members[0]["id"])
                try:
                    inspect_missing(ws, active, plan, task, members, root, previous)
                    added = True
                except (ValueError, KeyError, OSError, Plan9Error, subprocess.SubprocessError) as exc:
                    diagnostic(task, exc)
        if added:
            snapshots, previous = registered()

    # Each registered observation contributes independently. Prefer evidence for
    # this exact region when later inspections merely inherit the discovery.
    queued = {}
    reviews = {}
    lineage = plan_lineage(ws, active, plan)
    # Some task plans leave the target unknown until a qualified inspection.
    # Keep sibling regions from earlier inspections of the same target. A later
    # confirmed feature set supersedes the earlier ISA decisions for that function.
    confirmed = confirmed_targets(snapshots)
    for reference, inspection in snapshots:
        observations = checked_inspection(ws, reference, active, plan, lineage)
        for source in observations.values():
            context = source.get("context", {})
            if source["id"] in confirmed and (not context.get("target_features_known")
                    or set(context["features"]) != set(confirmed[source["id"]]["features"])):
                continue
            reviewed = set()
            if source.get("semantics"):
                reviewed = {row["id"] for row in read_json(verify_ref(ws, source["semantics"]))["regions"]}
            from plan9_regional import eligibility_reviews, isa_eligibility
            for item in eligibility_reviews(source):
                key = (source["id"], item["region_id"], item.get("template_id"), item["status"])
                reviews[key] = {**item, "task_id": inspection["task_id"], "function_id": source["id"],
                                "inspection": reference}
            for item in source.get("sve_regions", []):
                if (item.get("scope") == "whole_function" and item.get("contract_status") == "pending"
                        and isa_eligibility(source, item) == "supported"):
                    key = source["id"], item["region_id"], item["template_id"]
                    reviews[key] = {"task_id": inspection["task_id"], "function_id": key[0], "region_id": key[1],
                                    "template_id": key[2], "status": "pending", "inspection": reference,
                                    "next_action": "review_template_contract"}
            for region in opportunities(source):
                key = (source["id"], region["region_id"], region.get("template_id") or "")
                reviewed_here = (region.get("scope") == "whole_function" and bool(region.get("semantics"))
                                 and region["semantics"] == source.get("semantics") or region["region_id"] in reviewed)
                proved_here = any(row.get("kernel_match", {}).get("region_id") == region["region_id"]
                                  for row in (source.get("automatic_regions") or {}).get("regions", []))
                weight = 2 if reviewed_here else int(proved_here)
                prior = queued.get(key)
                # An inherited observation on a sibling's parent does not replace this region's reviewed source.
                # A new build environment always needs its own assembled and integrated candidate.
                if (prior is None or prior[2]["toolchain"] != inspection["toolchain"]
                        or prior[2]["features"] != inspection["features"] or weight > prior[0]
                        or weight == prior[0] and (prior[2]["parent_tree"] != inspection["parent_tree"]
                            or reviewed_here and prior[3].get("semantics") != source.get("semantics"))):
                    queued[key] = weight, reference, inspection, source, region
    jobs = []
    registered_by_ref = {(r["path"], r["sha256"]): item for r, item in snapshots}
    scheduled = {}
    # Prefer the latest revision of each candidate, retaining older receipts and resource plans for the report.
    for path in ws.path("asm_graph/resource-plans").glob("*/*.json"):
        saved = read_json(path)
        regional = saved.get("regional_sve")
        if not regional or saved.get("task_plan") != active:
            continue
        key = (regional["function_id"], regional["region_id"], regional.get("template_id") or "")
        if not key[2] and key not in queued:
            owner = next((row for target, row in queued.items() if key[:2] == target[:2]), None)
            if owner and saved["generation"]["mode"] == "compose":
                alternative = specialist_region(owner[3], saved)
                if alternative:
                    queued[key] = (*owner[:-1], alternative)
        bucket = scheduled.setdefault(key, {})
        prior = bucket.get(saved["candidate_id"])
        if prior is None or prior[0] < saved["revision"]:
            bucket[saved["candidate_id"]] = (saved["revision"], path)
    owners = {task["id"]: task for task in plan["tasks"]}
    trials = {task: entry_trials(ws, owner) for task, owner in owners.items()} if plan.get("runtime_context") else {}
    trial_issues = {(task, *key): entry_trial_issue(trial, owners[task])
                    for task, entries in trials.items() for key, trial in entries.items()}
    order = execution_order(ws, plan, queued) if execute else sorted(queued)
    for key in order:
        _, reference, inspection, source, region = queued[key]
        matched = False
        needs_trial = False
        task_id = inspection["task_id"]
        paths = list(sorted(scheduled.get(key, {}).values()))
        if task_id in trials:
            # Bind every production entry independently. One reusable test contract
            # per entry can drive both its local and complete-loop generation jobs.
            existing = {saved["regional_sve"]["entry"] for _, path in paths
                        if frozen_observation(saved := read_json(path), registered_by_ref, inspection)}
            for row in owners[task_id].get("business_entries", []):
                if source["id"] not in row["functions"] or row["entry"] in existing:
                    continue
                trial = trials[task_id].get((source["id"], row["entry"]))
                issue = trial_issues.get((task_id, source["id"], row["entry"]),
                                         "Supply an entry trial for this source function and production entry")
                if issue:
                    needs_trial = True
                    review = reviews.setdefault(("entry_trial", task_id, source["id"], row["entry"]), {
                        "status": "awaiting_entry_trial", "task_id": task_id, "function_id": source["id"],
                        "entry": row["entry"], "issue": issue, "regions": [],
                        "next_action": "prepare_shared_entry_trial" if owners[task_id]["write_paths"] else "assign_entry_write_owner"})
                    review["regions"].append({"region_id": key[1], "template_id": region.get("template_id"),
                                              "isa": region.get("isa"), "scope": region.get("scope", "region"),
                                              "inspection": reference})
                    continue
                if execute and trial:
                    try:
                        frozen = freeze_automatic(ws, root, reference, source, region, trial)
                        paths.append((1, verify_ref(ws, frozen)))
                        continue
                    except (ValueError, KeyError, OSError, Plan9Error) as exc:
                        diagnostic(task_id, exc, function_id=key[0], region_id=key[1], entry=row["entry"])
                needs_trial = True
                reviews[(*key, row["entry"])] = {
                    "task_id": task_id, "function_id": key[0], "region_id": key[1], "template_id": region.get("template_id"),
                    "scope": region.get("scope", "region"), "entry": row["entry"], "inspection": reference,
                    "isa": region.get("isa"), "status": "awaiting_entry_trial",
                    "next_action": "prepare_shared_entry_trial" if owners[task_id]["write_paths"] else "assign_entry_write_owner",
                }
        for _, path in paths:
            try:
                saved = read_json(path)
                observed = frozen_observation(saved, registered_by_ref, inspection)
                if not observed:
                    continue
                anchor, pinned, planned_region = observed
                if not plan.get("runtime_context") and source.get("semantics") != pinned.get("semantics"):
                    continue
                if prepare_only:
                    current_target_check(ws, saved, anchor, confirmed=confirmed)
                    slot = {"status": "scheduled", "resource_plan": ref(ws, path), "candidate_id": saved["candidate_id"],
                            "task_id": task_id, "function_id": key[0], "region_id": key[1], "entry": saved["regional_sve"]["entry"],
                            "scope": region.get("scope", "region"), "isa": region.get("isa", "sve"),
                            "model": saved["generation"]["mode"] == "compose" and not saved["generation"].get("recipe"),
                            "satisfied_regions": sorted(planned_region.get("satisfied_regions", []))}
                    if slot["isa"] == "sve" and "sve_specialist" in plan:
                        slot["sve_specialist"] = plan["sve_specialist"]
                    jobs.append(slot)
                    matched = True
                    continue
                result = execute_plan(ws, ref(ws, path), execute=execute, retry=retry, confirmed=confirmed)
                trial = trials.get(task_id, {}).get((source["id"], saved["regional_sve"]["entry"]))
                if execute:
                    result = template_alternative(ws, active, saved["inspection"], pinned, planned_region, trial, saved, result,
                                                  retry=retry, confirmed=confirmed)
                if planned_region.get("satisfied_regions"):
                    result["satisfied_regions"] = sorted(planned_region["satisfied_regions"])
                jobs.append(result)
                matched = True
            except MissingAttempt:
                if execute:
                    raise
                matched = True
                reviews[(*key, saved["regional_sve"]["entry"], saved["candidate_id"])] = {
                    "task_id": task_id, "function_id": key[0], "region_id": key[1], "isa": region.get("isa"),
                    "scope": region.get("scope", "region"), "entry": saved["regional_sve"]["entry"],
                    "status": "awaiting_generation", "next_action": "resume_scheduled_generation",
                    "resource_plan": ref(ws, path)}
            except CurrentTargetError:
                continue  # Keep other applicable contracts; otherwise this path needs a new plan.
            except (OSError, ValueError, TypeError, KeyError, Plan9Error) as exc:
                diagnostic(inspection["task_id"], exc, function_id=key[0], region_id=key[1])
        if not matched and not needs_trial:
            reviews[key] = {"task_id": inspection["task_id"], "function_id": key[0], "region_id": key[1],
                            "template_id": region.get("template_id"), "isa": region.get("isa"),
                            "status": "awaiting_resource_plan", "next_action": "freeze_resource_plan",
                            "inspection": reference}
    failed = errors or any(item["status"] not in {"generated", "scheduled"} for item in jobs)
    pending = [row for row in reviews.values() if row["status"] != "inapplicable"]
    return {"status": "generation_failed" if failed else "awaiting_plan_or_review" if pending else "scheduled" if prepare_only and jobs else "generated" if jobs else "empty",
            "jobs": jobs, "inspections": [reference for reference, _ in snapshots], "errors": errors,
            "reviews": list(reviews.values())}
