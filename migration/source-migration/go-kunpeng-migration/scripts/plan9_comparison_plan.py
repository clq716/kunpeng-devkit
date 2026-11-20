"""Bind a real archived inner implementation as the local arm of a whole-loop trial."""
import argparse
import json
from pathlib import Path

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def prepare_comparison(ws, job, jobs, reference, archive, saved, loop, folder, task):
    """Complete the entry's shared driver contract from the scheduled experiment."""
    trials = [row for row in task.get("entry_trials", []) if
              (row["function_id"], row["entry"]) == (job["function_id"], saved["regional_sve"]["entry"])]
    if not trials or not trials[0].get("comparison"):
        return
    from plan9_auto_plan import trial_for_region
    driver = trial_for_region(trials[0], job["region_id"])["comparison"]
    fields = ("input", "package", "benchmark", "switch_env")
    if not all(key in driver for key in fields) or driver["input"] not in saved["inputs"]:
        raise WorkspaceError("Bind the shared comparison driver to its production benchmark, switch and frozen input")
    outer = job["scope"] == "complete_loop"
    children = {row["region_id"]: row for row in loop.get("children", [])}
    if not outer:
        children = {job["region_id"]: loop}
    spec = {key: driver[key] for key in fields}
    if "source_oracle" in driver:
        if driver["source_oracle"] not in saved["inputs"]:
            raise WorkspaceError("Freeze the native source oracle before candidate generation")
        spec["source_oracle"] = driver["source_oracle"]
        if driver.get("source_effect_fields") not in saved["inputs"]:
            raise WorkspaceError("Freeze the source fields for each observable loop effect")
        spec["source_effect_fields"] = driver["source_effect_fields"]
    if "activity_input" in driver:
        spec["activity_input"] = driver["activity_input"]
    spec.update(entry=saved["regional_sve"]["entry"], result_tree=archive["result_tree"],
                function_id=job["function_id"], region_id=job["region_id"], attempt=job["attempt"], archive=reference,
                trial_kind="complete_loop" if outer else "region", local_region_ids=sorted(children),
                test=saved["first_entry"]["test"], overlays=saved["first_entry"]["overlays"])
    local_isas = set()
    if outer:
        spec["local_archives"] = {}
        for candidate in sorted(jobs, key=lambda row: (row.get("isa") != job["isa"], row["region_id"],
                                                        row["receipt"]["sha256"])):
            region = candidate["region_id"]
            if (region not in children or candidate["function_id"] != job["function_id"]
                    or candidate["status"] != "generated" or not candidate.get("resource_plan")):
                continue
            path = ws.path("reports/plan9-candidates") / candidate["candidate_id"] / str(candidate["revision"]) / "replay.json"
            if not path.is_file():
                continue
            local = read_json(path)
            plan = read_json(verify_ref(ws, candidate["resource_plan"]))
            if (local.get("status") == "recorded" and local["resources"]["plan"] == candidate["resource_plan"]
                    and local["resources"]["generation_attempt"] == candidate["receipt"]
                    and plan["task_plan"] == saved["task_plan"] and plan["regional_sve"]["entry"] == spec["entry"]):
                spec["local_archives"][region] = ref(ws, path)
                local_isas.add(candidate["isa"])
                break
        if children and not spec["local_archives"]:
            raise WorkspaceError("Integrate one scheduled local alternative at this entry before comparing the complete loop")
        spec["local_region_ids"] = sorted(spec["local_archives"])
    else:
        local_isas.add(job["isa"])
    local_lines = {line for region in spec["local_region_ids"] for line in children[region].get("source_lines", [])}
    effects = loop.get("effects", []) if outer else []
    spec["effects"] = sorted({f"{r['block']}:{r['line']}:{r['kind']}" for r in effects})
    if outer:
        spec["outer_effects"] = sorted({f"{r['block']}:{r['line']}:{r['kind']}" for r in effects if r["line"] not in local_lines})
    if outer:
        from plan9_commit_boundary import frozen_contract
        boundary = frozen_contract(ws, saved, spec)
        if boundary:
            spec["boundary_contract"] = boundary
    for isa in ("sve", "neon"):
        modes = ["local"] if isa in local_isas else []
        if outer and job["isa"] == isa:
            modes.append("whole")
        spec["require_" + isa] = modes
    folder.mkdir(parents=True, exist_ok=True)
    try:
        write_json(folder / "spec.json", spec)
    except FileExistsError:
        if read_json(folder / "spec.json") != spec:
            raise WorkspaceError("A different comparison was prepared concurrently")


def prepare_pair(ws, outer_path, local_path):
    from plan9_sve_execution import read_attempt
    from plan9_tasks import active_plan, task_plan_lock

    with task_plan_lock(ws):
        active, plan = active_plan(ws)
        rows = []
        for path in (outer_path, local_path):
            reference = ref(ws, path)
            archive = read_json(verify_ref(ws, reference))
            resource = read_json(verify_ref(ws, archive["resources"]["plan"]))
            attempt = archive["resources"]["generation_attempt"]
            generated = read_attempt(ws, attempt)
            canonical = ws.path("reports/plan9-candidates") / generated["candidate_id"] / str(generated["revision"]) / "replay.json"
            if (canonical != ws.path(path) or archive.get("status") != "recorded" or generated["status"] != "generated"
                    or resource["task_plan"] != active or generated["resource_plan"] != archive["resources"]["plan"]):
                raise WorkspaceError("Select recorded outer and local candidates from the same active generation plan")
            rows.append((reference, archive, resource, dict(generated, receipt=attempt, attempt=attempt)))
        reference, archive, resource, outer = rows[0]
        local = rows[1][3]
        if outer["scope"] != "complete_loop" or local["scope"] == "complete_loop":
            raise WorkspaceError("Select the complete loop and one of its independently generated children")
        loop = read_json(verify_ref(ws, outer["job"]))["region"]
        owner = next(task for task in plan["tasks"] if task["id"] == outer["task_id"])
        folder = ws.path(outer_path).parent / "loop-comparisons" / outer["attempt"]["sha256"]
        prepare_comparison(ws, outer, [local], reference, archive, resource, loop, folder, owner)
        return ref(ws, folder / "spec.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("work-dir", "repo", "outer", "local"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare_pair(Workspace(args.work_dir, args.repo), args.outer, args.local)))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.exit(2, f"plan9_comparison_plan: {exc}\n")
