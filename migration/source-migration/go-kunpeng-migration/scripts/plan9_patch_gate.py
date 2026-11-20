#!/usr/bin/env python3
"""Reconstruct and publish a verified main-project Plan 9 delivery."""

import argparse
import json
import os
from pathlib import PurePosixPath
import re
import sys
import tempfile

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import plan9_resources as resources
from plan9_performance_gate import delivery_completion, performance_proposal
from plan9_scan import ASSEMBLY_SUFFIXES, bind_native_method, load_routes, route_artifact
from plan9_tasks import active_plan, check_current_text_scope, task_plan_lock
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


BUILD_KINDS = {"amd64_build", "arm64_build"}
CANDIDATE_KINDS = {"differential", "dispatch", "coverage", "performance"}
CHECK_KINDS = BUILD_KINDS | CANDIDATE_KINDS | {"fallback", "asmdecl", "specialty"}
DISPOSITIONS = {"not_generated", "generation_failed", "integration_failed", "tested_not_selected", "unverified", "withdrawn"}


def candidate_key(entry):
    candidate_id, revision = entry["candidate_id"], entry["revision"]
    if (not isinstance(candidate_id, str) or not candidate_id or
            any(not char.isascii() or not (char.isalnum() or char in "-_.") for char in candidate_id) or
            candidate_id in {".", ".."} or type(revision) is not int or revision < 1):
        raise WorkspaceError("Invalid candidate_id or revision")
    return candidate_id, revision


def required_checks(entries, selected, excluded, *, withdrawn=None, retained_assembly=False):
    ids, kinds, covered = set(), set(), set()
    differential_tests = {key: set() for key in selected}
    removed = ({name for name, _ in excluded} - {name for name, _ in selected}
               if withdrawn is None else withdrawn)
    fallback = set()
    retained_check = False
    for entry in entries:
        check_id, kind = entry["id"], entry["kind"]
        if not isinstance(check_id, str) or not check_id.strip() or check_id in ids:
            raise WorkspaceError("Missing or duplicate required check id")
        if kind not in CHECK_KINDS:
            raise WorkspaceError(f"Unsupported required check kind: {kind}")
        if "intent" in entry and (kind != "performance" or entry["intent"] not in ("entry_selection", "public_default")):
            raise WorkspaceError(f"Invalid performance check intent: {check_id}")
        ids.add(check_id)
        kinds.add(kind)
        if kind in {"differential", "dispatch", "fallback", "specialty"}:
            tests = entry["tests"]
            if (not isinstance(tests, list) or not tests or
                    any(not isinstance(test, str) or not test.startswith("Test") for test in tests) or
                    len(tests) != len(set(tests))):
                raise WorkspaceError(f"Expected distinct named Go tests for check {check_id}")
        if kind == "fallback" and ("candidate_id" in entry or "revision" in entry):
            target = entry["candidate_id"] if withdrawn is None else candidate_key(entry)
            if target not in removed:
                raise WorkspaceError(f"Check {check_id} does not refer to a withdrawn candidate")
            fallback.add(target)
        elif kind == "coverage" and retained_assembly and not ({"candidate_id", "revision"} & entry.keys()):
            # Coverage for an approved retained assembly path has no candidate revision.
            retained_check = True
        elif entry.get("intent") == "public_default":
            if ({"candidate_id", "revision"} & entry.keys()) and candidate_key(entry) not in selected:
                raise WorkspaceError(f"Check {check_id} does not refer to a selected candidate revision")
        elif kind in CANDIDATE_KINDS or "candidate_id" in entry or "revision" in entry:
            key = candidate_key(entry)
            if key not in selected:
                raise WorkspaceError(f"Check {check_id} does not refer to a selected candidate revision")
            covered.add((key, kind))
            if kind == "differential":
                differential_tests[key].update(entry["tests"])

    missing = BUILD_KINDS - kinds
    if (selected or retained_check) and "asmdecl" not in kinds:
        missing.add("asmdecl")
    if missing:
        raise WorkspaceError("Missing required check kinds: " + ", ".join(sorted(missing)))
    if removed - fallback:
        raise WorkspaceError("Missing fallback checks for: " + ", ".join(map(str, sorted(removed - fallback))))
    for key in sorted(selected):
        missing = CANDIDATE_KINDS - {kind for candidate, kind in covered if candidate == key}
        if missing:
            raise WorkspaceError(f"Missing checks for {key[0]} revision {key[1]}: " + ", ".join(sorted(missing)))
        missing = set(selected[key]["differential_tests"]) - differential_tests[key]
        if missing:
            raise WorkspaceError(f"Missing archived differential tests for {key[0]} revision {key[1]}: "
                                 + ", ".join(sorted(missing)))
    return entries


def check_paths(entries):
    if not isinstance(entries, list):
        raise WorkspaceError("Expected a list of approved source and configuration paths")
    paths = set()
    for path in entries:
        parsed = PurePosixPath(path)
        if (parsed.is_absolute() or "." == path or not parsed.parts or "\0" in path or
                parsed.as_posix() != path or ".." in parsed.parts or ".git" in parsed.parts):
            raise WorkspaceError(f"Invalid approved source or configuration path: {path!r}")
        if path in paths:
            raise WorkspaceError(f"Duplicate approved path: {path}")
        paths.add(path)
    return paths


def delivery_paths(workspace, before, after, checkout):
    rows = workspace.git_bytes(
        "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
        before, after, "--", cwd=checkout,
    )
    paths = set()
    for row in rows.split(b"\0"):
        if row:
            inserted, deleted, raw_path = row.split(b"\t", 2)
            path = os.fsdecode(raw_path)
            if inserted == b"-" or deleted == b"-":
                raise WorkspaceError(f"Binary change is outside the source patch: {path}")
            paths.add(path)
    return paths


def candidate_patch(workspace, replay_ref, base_commit):
    path = verify_ref(workspace, replay_ref)
    replay = read_json(path)
    key = candidate_key(replay)
    expected = workspace.root / "reports" / "plan9-candidates" / key[0] / str(key[1]) / "replay.json"
    if path != expected:
        raise WorkspaceError(f"Unexpected replay archive location: {path}")
    if (replay["schema_version"] != 1 or replay["status"] != "recorded" or
            replay["base_commit"] != base_commit):
        raise WorkspaceError(f"Candidate {key[0]} revision {key[1]} has no complete archive for this baseline")
    tests = replay["differential_tests"]
    if (not isinstance(tests, list) or not tests or
            any(not isinstance(test, str) or not test.startswith("Test") for test in tests)):
        raise WorkspaceError(f"Revision {key[1]} of {key[0]} has no archived differential tests")
    for item in replay["validation_inputs"]:
        verify_ref(workspace, item["archived"])
    if replay.get("resources"):
        from plan9_entry_use import bind_use
        replay["resources"] = bind_use(workspace, replay["resources"], replay["result_tree"], tests, replay.get("toolchain"))
    return key, replay


def excluded_revision(workspace, item, key, base_commit, current):
    path = workspace.path(f"reports/plan9-candidates/{key[0]}/{key[1]}/replay.json")
    prior = read_json(path) if path.is_file() else None
    if prior and (candidate_key(prior) != key or prior["base_commit"] != base_commit):
        raise WorkspaceError(f"Exclusion archive does not match revision {key}")
    status = item.get("status")
    state = prior["status"] if prior else "not_generated"
    if status not in DISPOSITIONS:
        raise WorkspaceError(f"Record an explicit exclusion status for revision {key}")
    expected = status if status in {"not_generated", "generation_failed", "integration_failed"} else "recorded"
    if state != expected:
        raise WorkspaceError(f"Exclusion status does not match the archive for revision {key}")
    if status in {"generation_failed","integration_failed"}:
        verify_ref(workspace, prior["failure_log"])
    if status == "integration_failed":
        from plan9_failed_entry import checked_failure
        evidence = prior["resources"]
        checked_failure(workspace, {**evidence,"resource_plan":evidence["plan"]})
    if status == "tested_not_selected" and "evidence" not in item:
        raise WorkspaceError(f"Tested revision {key} needs its validation evidence")
    if status != "withdrawn":
        if "withdrawal" in item:
            raise WorkspaceError(f"Only a withdrawn revision can carry withdrawal evidence: {key}")
        return False

    withdrawal = item["withdrawal"]
    previous = read_json(verify_ref(workspace, withdrawal["proposal"]))
    if (previous["base_commit"] != base_commit
            or not any(candidate_key(entry) == key and verify_ref(workspace, entry["replay"]) == path
                       for entry in previous["candidates"])):
        raise WorkspaceError(f"Withdrawn revision {key} was not selected in the referenced proposal")
    check_checkout(workspace, previous)
    prior_tree = workspace.tree(previous["result_tree"])
    if prior_tree == current:
        raise WorkspaceError(f"Withdrawn revision {key} has the same delivery tree")
    affected = check_paths(withdrawal["paths"])
    changed = delivery_paths(workspace, prior_tree, current, workspace.repo)
    replay_paths = delivery_paths(workspace, prior["parent_tree"], prior["result_tree"], workspace.repo)
    if not affected or not affected <= changed or not affected & replay_paths:
        raise WorkspaceError(f"Withdrawn revision {key} needs changed delivery paths tied to its earlier patch")
    # A fallback in the final patch needs its own executable check. A previous
    # path left at baseline is outside this patch and is reported in history.
    covered_paths = delivery_paths(workspace, workspace.commit_tree(base_commit), current, workspace.repo)
    return bool(affected & covered_paths)


def fallback_selection(ws, active, task_plan, selection, tree, report):
    from plan9_first_entry import verified_fallback

    result = []
    for disposition in selection.get("function_dispositions", []):
        target = disposition.get("target")
        if disposition["status"] != "retained" or not target or not resources.go_implementation(target):
            continue
        function = disposition["function_id"]
        entries = {entry["entry"] for task in task_plan["tasks"] for entry in task.get("business_entries", [])
                   if function in entry["functions"]}
        if not entries:
            raise WorkspaceError("Bind the retained Go implementation to a planned business entry")
        if any(row["function_id"] == function and "next_stage" in row for row in report.get("regional_sve", [])):
            raise WorkspaceError("Resolve the retained function's feasible regional candidates before selecting pure Go")
        seen = set()
        for receipt in disposition.get("fallback_entries", []):
            saved = verified_fallback(ws, active, task_plan, receipt, final_tree=tree)
            spec = saved["spec"]
            if (spec["function_id"] != function or spec["entry"] not in entries - seen
                    or saved["first_entry"]["implementation"] != target
                    or saved["first_entry"]["test"] not in disposition.get("fallback_tests", [])
                    or not resources.check_names(selection["required_checks"], "fallback", disposition["fallback_tests"])):
                raise WorkspaceError("The retained Go target and its named fallback checks must match the tested entry")
            seen.add(spec["entry"])
            result.append((saved, receipt))
        if entries != seen:
            raise WorkspaceError("Supply a passing authorized Go fallback receipt for each retained business entry")
    return result


def selection_proposal(workspace, selection_ref, checkout, *, require_resources=False):
    selection = read_json(verify_ref(workspace, selection_ref))
    if selection["schema_version"] != 1:
        raise WorkspaceError("Expected selection schema_version=1")
    base_commit = workspace.commit(selection["base_commit"])
    task_plan_ref, task_plan = active_plan(workspace, required=require_resources)
    check_current_text_scope(task_plan)
    if require_resources:
        from plan9_tasks import require_sve_execution_plan
        require_sve_execution_plan(task_plan)
    stage_four = None
    baseline = workspace.commit_tree(base_commit)
    for field in ("common", "candidates", "excluded", "required_checks"):
        if not isinstance(selection[field], list):
            raise WorkspaceError(f"Expected a list for selection.{field}")
    paths = check_paths(selection["paths"])
    current = baseline
    units, selected, candidates, common_ids = [], {}, [], set()
    for item in selection["common"]:
        name = item["id"]
        if not isinstance(name, str) or not name.strip() or name in common_ids:
            raise WorkspaceError("Missing or duplicate common patch id")
        common_ids.add(name)
        units.append((f"common patch {name}", item, True))
    for reference in selection["candidates"]:
        key, archive = candidate_patch(workspace, reference, base_commit)
        if key in selected or any(candidate_id == key[0] for candidate_id, _ in selected):
            raise WorkspaceError(f"Multiple selected versions of candidate {key[0]}")
        selected[key] = archive
        candidates.append({
            "candidate_id": key[0], "revision": key[1], "replay": reference,
            "differential_tests": archive["differential_tests"],
            "validation_inputs": archive["validation_inputs"],
        })
        units.append((f"candidate {key[0]} revision {key[1]}", archive, False))

    excluded = {}
    for item in selection["excluded"]:
        key = candidate_key(item)
        if key in selected or key in excluded:
            raise WorkspaceError(f"Candidate {key[0]} revision {key[1]} is also selected or already excluded")
        if not isinstance(item["reason"], str) or not item["reason"].strip():
            raise WorkspaceError(f"Missing exclusion reason for {key[0]} revision {key[1]}")
        if "evidence" in item:
            verify_ref(workspace, item["evidence"])
        excluded[key] = item

    scan_routes = None
    if task_plan and task_plan.get("schema_version") == 2:
        scan_routes = read_json(route_artifact(workspace.root, task_plan["scan"]))["source_routes"]
    routes = load_routes(workspace.root, scan_routes)[0] if scan_routes is not None else {}
    patches = []
    for name, unit, common in units:
        if workspace.tree(unit["parent_tree"]) != current:
            raise WorkspaceError(f"Parent tree mismatch for {name}; prepare a new integrated revision")
        after = workspace.tree(unit["result_tree"])
        if common:
            routes = check_common_assembly(
                workspace, current, after, unit, scan_routes, routes, selection["required_checks"])
        elif routes:
            cross_route_paths = {path for path in changed_paths(workspace, current, after)
                                 if routes.get(path, {}).get("route") in {"native", "unknown"}
                                 or (routes.get(path, {}).get("route") == "cgo-gas"
                                     and PurePosixPath(path).suffix in ASSEMBLY_SUFFIXES)}
            if cross_route_paths:
                raise WorkspaceError("Candidate archive crosses source routes: " + ", ".join(sorted(cross_route_paths)))
        current = after
        patches.append((name, verify_ref(workspace, unit["patch"]), current))

    withdrawn = ({key for key, item in excluded.items()
                  if excluded_revision(workspace, item, key, base_commit, current)}
                 if task_plan is not None else None)
    resource_report = resources.delivery_resources(
        workspace, selection, selected, required=require_resources, active=(task_plan_ref, task_plan),
        result_tree=current)
    if task_plan and task_plan.get("sve_execution_version"):
        from plan9_regional import stage4_integration
        from plan9_sve_execution import validate_attempts
        fallbacks = fallback_selection(workspace, task_plan_ref, task_plan, selection, current, resource_report)
        execution = validate_attempts(workspace, task_plan_ref, task_plan)
        stage_four = stage4_integration(workspace, task_plan_ref, task_plan, execution, fallbacks=fallbacks)
        if stage_four["status"] != "ready":
            raise WorkspaceError("Resume Stage 4 SVE generation and real-entry integration: "
                                 + json.dumps(stage_four, ensure_ascii=False))
    selected_files = set((resource_report or {}).get("arm64_assembly_selection", {}).get("selected", []))
    proposal = {
        "schema_version": 1,
        "base_commit": base_commit,
        "base_tree": baseline,
        "result_tree": current,
        "checkout": workspace.relative(checkout),
        "selection": selection_ref,
        "paths": sorted(paths),
        "candidates": candidates,
        "excluded": selection["excluded"],
        "required_checks": required_checks(
            selection["required_checks"], selected, excluded, withdrawn=withdrawn,
            retained_assembly=any(item["status"] == "retained" and resources.assembly_source(item.get("target"))
                                  and item["target"]["file"] in selected_files
                                  for item in selection.get("function_dispositions", []))),
    }
    if stage_four is not None:
        proposal["sve_handoff"] = stage_four
    if task_plan and task_plan.get("runtime_context"):
        from plan9_stage4 import require_completion
        proposal["stage4_completion"] = require_completion(workspace, task_plan_ref, task_plan)
    if resource_report is not None:
        from plan9_regional import check_delivery_context, integration_for

        if stage_four is not None:
            check_delivery_context(workspace, stage_four["jobs"], resource_report)
            entries = [row for row in stage_four["jobs"] if row.get("business_entry")]
            if entries:
                resource_report["stage4_entries"] = entries
        regional = {candidate_key(row): row for row in resource_report["candidates"]
                    if row["status"] == "selected" and row.get("regional_sve")}
        for check in proposal["required_checks"]:
            if check["kind"] != "performance" or check.get("intent") == "public_default":
                continue
            row = regional.get(candidate_key(check))
            if row:
                region = row["regional_sve"]
                integration = integration_for(region, row["entries"])
                check["regional_sve"] = {**region, "dispatch_tests": (integration or {}).get("dispatch_tests", []),
                                         "differential_tests": selected[candidate_key(check)]["differential_tests"]}
        proposal.update(resource_usage=resource_report, task_plan=task_plan_ref,
                        completion=resource_report["completion"], driver_summary_version=1)
    performance_proposal(workspace, proposal, selection, task_plan)
    return proposal, patches


def changed_paths(workspace, before, after):
    paths = workspace.git_bytes(
        "diff", "--name-only", "-z", "--diff-filter=ADMT", "--no-renames",
        before, after, "--",
    )
    return {os.fsdecode(path) for path in paths.split(b"\0") if path}


def check_common_assembly(workspace, before, after, unit, scan_routes, prior_routes, checks):
    changed = changed_paths(workspace, before, after)
    if scan_routes is not None:
        routes, chain = load_routes(workspace.root, unit.get("assembly_routes", scan_routes))
        if scan_routes not in chain:
            raise WorkspaceError("Common patch source routes must extend the routes used for DevKit")
        for name, previous in prior_routes.items():
            if name not in routes or previous["route"] == "unknown":
                routes.setdefault(name, previous)
                continue
            if routes[name]["route"] != previous["route"]:
                raise WorkspaceError(f"Cannot change a confirmed source route at delivery: {name}")
            if previous["route"] == "native" and "method" in routes[name]:
                routes[name] = bind_native_method(previous, routes[name]["method"])
            else:
                routes[name] = previous
        specialty = {}
        for path in sorted(changed):
            route = routes.get(path, {}).get("route")
            if route == "unknown":
                raise WorkspaceError(f"Resolve the source route before publishing this path: {path}")
            if route == "native":
                specialty[path] = route
            elif PurePosixPath(path).suffix in ASSEMBLY_SUFFIXES:
                if route != "cgo-gas":
                    raise WorkspaceError(f"Ordinary Plan 9 assembly needs a candidate archive: {path}")
                specialty[path] = route
        declared = set()
        for declaration in unit.get("assembly_evidence", []):
            path = declaration["path"]
            if path not in specialty or path in declared:
                raise WorkspaceError(f"Unexpected or duplicate common patch source evidence: {path}")
            evidence_path = route_artifact(workspace.root, declaration["evidence"])
            evidence = read_json(evidence_path)
            route = specialty[path]
            if (evidence_path.is_relative_to(workspace.repo) or evidence.get("schema_version") != 1 or
                    evidence.get("route") != route or evidence.get("path") != path or
                    (evidence.get("parent_tree"), evidence.get("result_tree")) != (before, after)):
                raise WorkspaceError(f"Source validation evidence does not match this patch: {path}")
            method = evidence.get("method")
            if not isinstance(method, str) or not method.strip():
                raise WorkspaceError(f"Record the original generator or CGO build method for: {path}")
            log = route_artifact(workspace.root, evidence["log"])
            if log.is_relative_to(workspace.repo) or not log.stat().st_size:
                raise WorkspaceError(f"Missing independent source validation log: {path}")
            if route == "native":
                recorded = routes[path].get("method")
                bound_route = bind_native_method(routes[path], method)
                if recorded is None:
                    # Older route manifests named generators in free text or in the build log.
                    pattern = re.compile(rb"(?<![\w.-])" + re.escape(method.encode()) + rb"(?![\w.-])")
                    with log.open("rb") as stream:
                        matches = pattern.search(routes[path]["evidence"].encode()) or any(
                            pattern.search(line) for line in stream)
                    if not matches:
                        raise WorkspaceError(f"Native generation method does not match source or generation evidence: {path}")
                routes[path] = bound_route
            if not any(check.get("kind") == "specialty" and path in check_paths(check.get("paths", [])) for check in checks):
                raise WorkspaceError(f"Add a scoped final specialty runtime check for: {path}")
            declared.add(path)
        if specialty.keys() - declared:
            raise WorkspaceError("Missing Native or CGO/GAS source evidence: " + ", ".join(sorted(specialty.keys() - declared)))
        return routes

    assembly = {path for path in changed if path.endswith(".s")}
    native = set()
    for entry in unit.get("native_assembly", []):
        verify_ref(workspace, entry["evidence"])
        native.add(entry["path"])
    missing = assembly - native
    if missing:
        raise WorkspaceError("Assembly changes require a candidate archive or Native evidence: "
                             + ", ".join(sorted(missing)))
    if native - assembly:
        raise WorkspaceError("Native declarations must refer to assembly changed by this common patch")
    return prior_routes


def verify_exclusions(workspace, proposal):
    selected = {candidate_key(entry) for entry in proposal["candidates"]}
    excluded = {candidate_key(entry): entry for entry in proposal["excluded"]}
    archive = workspace.path("reports/plan9-candidates")
    found = set()
    for path in archive.glob("*/*/replay.json"):
        record = read_json(workspace.path(path))
        if record["base_commit"] == proposal["base_commit"]:
            key = candidate_key(record)
            expected = archive / key[0] / str(key[1]) / "replay.json"
            if path != expected or record["schema_version"] != 1:
                raise WorkspaceError(f"Invalid replay archive: {path}")
            found.add(key)
    missing = found - selected - excluded.keys()
    if missing:
        raise WorkspaceError("List unselected archived revisions in excluded: " + str(sorted(missing)))
    planned = {candidate_key(entry) for entry in proposal.get("resource_usage", {}).get("candidates", [])}
    for key in excluded.keys() - found - planned:
        if "evidence" not in excluded[key]:
            raise WorkspaceError(f"Missing archive or other evidence for excluded revision {key}")


def reconstruct(workspace, proposal, patches, destination):
    checkout = workspace.checkout(proposal["base_tree"], destination)
    for name, path, expected in patches:
        workspace.apply_patch(checkout, path)
        if workspace.index_tree(checkout) != expected:
            raise WorkspaceError(f"Applied production tree differs from the declared result for {name}")
    actual_paths = delivery_paths(workspace, proposal["base_tree"], proposal["result_tree"], checkout)
    expected_paths = set(proposal["paths"])
    if actual_paths != expected_paths:
        raise WorkspaceError(
            f"Production paths do not match approval (additional: {sorted(actual_paths - expected_paths)}, "
            f"missing: {sorted(expected_paths - actual_paths)})"
        )
    return checkout


def pending_sve(proposal):
    return [row for row in proposal.get("resource_usage", {}).get("regional_sve", []) if "next_stage" in row]


def check_sve_handoff(proposal, *, final=False):
    pending = [item for item in pending_sve(proposal) if final or item["next_stage"] == 4]
    if pending:
        tasks = ", ".join(f"{item['function_id']} / {item.get('region_id', 'review')} (Stage {item['next_stage']})"
                          for item in pending)
        raise WorkspaceError("SVE execution is incomplete. Resume the listed work: " + tasks)


def prepare(workspace, args):
    destination = workspace.fresh_path(args.output)
    proposal_path = workspace.fresh_path(destination.with_name(destination.name + ".proposal.json"))
    with task_plan_lock(workspace):
        proposal, patches = selection_proposal(workspace, ref(workspace, args.selection), destination,
                                             require_resources=getattr(args, "require_resources", False))
        check_sve_handoff(proposal)
        verify_exclusions(workspace, proposal)
        reconstruct(workspace, proposal, patches, destination)
        write_json(proposal_path, proposal)
    return {
        "status": "prepared",
        "proposal": ref(workspace, proposal_path),
        "checkout": proposal["checkout"],
        "result_tree": proposal["result_tree"],
        **({"completion": proposal["completion"], "pending_sve": pending_sve(proposal)}
           if "resource_usage" in proposal else {}),
    }


def check_checkout(workspace, proposal):
    root = workspace.path(proposal["checkout"])
    if (workspace.git("rev-parse", "--show-toplevel", cwd=root) != str(root) or
            workspace.git("rev-parse", "--absolute-git-dir", cwd=root) != str(root / ".git") or
            (root / ".git").resolve() != root / ".git"):
        raise WorkspaceError("Prepared production checkout has changed")
    if (workspace.index_tree(root) != proposal["result_tree"] or
            workspace.git_bytes("diff", "--raw", "-z", "--no-ext-diff", "--no-textconv", "--", cwd=root) or
            workspace.git_bytes("ls-files", "--others", "-z", cwd=root)):
        raise WorkspaceError("Prepared production checkout differs from the verified tree; prepare and verify again")


def publish(workspace, args):
    with task_plan_lock(workspace):
        return publish_selected(workspace, args)


def current_proposal(workspace, saved, *, require_resources=False):
    if "task_plan" in saved and saved["task_plan"] != active_plan(workspace, required=True)[0]:
        raise WorkspaceError("The active task plan changed after preparation; prepare and verify the new delivery")
    proposal, patches = selection_proposal(
        workspace, saved["selection"], workspace.path(saved["checkout"]), require_resources=require_resources)
    if saved != proposal:
        raise WorkspaceError("Proposal no longer matches the original selection and replay archives")
    return proposal, patches


def check_stage_five_proposal(workspace, saved):
    # Managed Stage 5 always uses the selection reconstructed from Stage 4,
    # including discoveries added after a checkout was prepared. Standalone
    # verification workspaces created without a migration plan keep their API.
    active, _ = active_plan(workspace)
    if active is not None or "task_plan" in saved:
        if saved.get("task_plan") != active or "selection" not in saved:
            raise WorkspaceError("Managed Stage 5 needs a proposal prepared for the active task plan")
        current_proposal(workspace, saved, require_resources=True)
        check_sve_handoff(saved)


def verified_delivery(workspace, proposal_ref, verification_ref, *, require_resources):
    from plan9_verify import validate_receipt

    proposal_path = verify_ref(workspace, proposal_ref)
    verification_path = verify_ref(workspace, verification_ref)
    proposal, patches = current_proposal(workspace, read_json(proposal_path), require_resources=require_resources)
    check_sve_handoff(proposal, final=True)
    verify_exclusions(workspace, proposal)
    check_checkout(workspace, proposal)
    verification = validate_receipt(workspace, proposal_path, verification_path)
    return proposal, patches, verification


def final_diff(workspace, proposal, cwd):
    return workspace.git_bytes(
        "diff", "--patch", "--full-index", "--no-renames", "--no-color",
        "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
        proposal["base_tree"], proposal["result_tree"], "--", cwd=cwd,
    )


def published_paths(workspace):
    reports = workspace.root / "reports"
    paths = tuple(reports / name for name in ("migration.patch", "plan9-resource-usage.md", "plan9-publication.json"))
    if any(workspace.path(path) != path or path.is_symlink() for path in paths):
        raise WorkspaceError("Use the canonical reports directory and regular files for publication")
    return paths


def publication_state(workspace, proposal, proposal_ref, verification, verification_ref):
    patch, summary, _ = published_paths(workspace)
    changed = proposal["base_tree"] != proposal["result_tree"]
    result = {"schema_version": 1, "status": "published" if changed else "no_changes",
              "proposal": proposal_ref, "verification": verification_ref, "result_tree": proposal["result_tree"]}
    if changed:
        result["patch"] = ref(workspace, patch)
    elif patch.exists():
        raise WorkspaceError("A no-changes publication cannot point to a pre-existing migration.patch")
    if "resource_usage" in proposal:
        result["resource_summary"] = ref(workspace, summary)
        result["completion"] = delivery_completion(proposal, verification)
        result["task_plan"] = proposal["task_plan"]
    if "performance_selection" in verification:
        result["performance_selection"] = verification["performance_selection"]
    return result


def publish_selected(workspace, args):
    proposal_ref = ref(workspace, args.proposal)
    verification_ref = ref(workspace, args.verification)
    proposal, patches, verification = verified_delivery(
        workspace, proposal_ref, verification_ref, require_resources=getattr(args, "require_resources", False))
    target, summary, receipt = published_paths(workspace)
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".plan9-publish-", dir=target.parent) as tmp:
        scratch = workspace.path(tmp)
        reconstructed = reconstruct(workspace, proposal, patches, scratch / "delivery")
        changed = proposal["base_tree"] != proposal["result_tree"]
        if changed:
            staged_patch = scratch / target.name
            staged_patch.write_bytes(final_diff(workspace, proposal, reconstructed))
            base = workspace.checkout(proposal["base_tree"], scratch / "patch-check")
            workspace.apply_patch(base, staged_patch)
            if workspace.index_tree(base) != proposal["result_tree"]:
                raise WorkspaceError("Final patch did not reproduce the full verified production tree")
        elif target.exists():
            previous = read_json(receipt) if receipt.is_file() else {}
            if previous.get("patch") != ref(workspace, target):
                raise WorkspaceError("Unpublished migration.patch conflicts with the no-changes result")
        verify_ref(workspace, proposal_ref)
        verify_ref(workspace, verification_ref)
        check_checkout(workspace, proposal)
        if "resource_usage" in proposal:
            staged_summary = scratch / summary.name
            staged_summary.write_text(resources.render_summary(proposal["resource_usage"]), encoding="utf-8")
            os.replace(staged_summary, summary)
        if changed:
            os.replace(staged_patch, target)
        elif target.exists():
            target.unlink()
        status = publication_state(workspace, proposal, proposal_ref, verification, verification_ref)
        staged_receipt = scratch / receipt.name
        write_json(staged_receipt, status)
        os.replace(staged_receipt, receipt)
    return {**status, "publication": ref(workspace, receipt)}


def report(workspace, args=None):
    """Read and independently revalidate the published artifacts without running benchmarks again."""
    with task_plan_lock(workspace):
        target, summary, receipt = published_paths(workspace)
        if not receipt.is_file():
            raise WorkspaceError("Missing reports/plan9-publication.json. Complete formal verification and publish first")
        saved = read_json(receipt)
        proposal, _, verification = verified_delivery(
            workspace, saved["proposal"], saved["verification"],
            require_resources=getattr(args, "require_resources", True))
        actual = publication_state(workspace, proposal, saved["proposal"], verification, saved["verification"])
        if saved != actual:
            raise WorkspaceError("Published artifacts differ from the formal publication receipt")
        if actual["status"] == "published" and target.read_bytes() != final_diff(workspace, proposal, workspace.repo):
            raise WorkspaceError("Published patch differs from the verified project tree")
        if "resource_usage" in proposal and summary.read_bytes() != resources.render_summary(proposal["resource_usage"]).encode():
            raise WorkspaceError("Published resource summary differs from the verified proposal")
        return {**actual, "publication": ref(workspace, receipt)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    pilot = commands.add_parser("fallback-entry", help="Run an authorized retained Go entry on the ARM64 result tree")
    pilot.add_argument("--spec", required=True)
    pilot.add_argument("--result-tree", required=True)
    pilot.add_argument("--qemu", help="Use this ARM64 runner for functional checks on a non-ARM64 host")
    pilot.add_argument("--timeout", type=int, default=300)
    prepare_command = commands.add_parser("prepare", help="Reconstruct the exact production tree for phase 5")
    prepare_command.add_argument("--selection", required=True)
    prepare_command.add_argument("--output", required=True)
    publish_command = commands.add_parser("publish", help="Publish only the verified phase 5 tree")
    publish_command.add_argument("--proposal", required=True)
    publish_command.add_argument("--verification", required=True)
    commands.add_parser("report", help="Verify the formal publication receipt before reporting a delivery")
    args = parser.parse_args(argv)
    args.require_resources = True
    try:
        workspace = Workspace(args.work_dir, args.repo)
        if args.command in {"prepare", "publish"}:
            from plan9_stage4 import require_current_protocol
            require_current_protocol(workspace)
        from plan9_first_entry import run_fallback
        result = {"prepare": prepare, "publish": publish, "report": report,
                  "fallback-entry": run_fallback}[args.command](workspace, args)
    except (WorkspaceError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
