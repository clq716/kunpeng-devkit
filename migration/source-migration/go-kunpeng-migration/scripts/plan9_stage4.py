"""Close the active Stage 4 run using the evidence checked by its production runners."""

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from plan9_regional import opportunities, stage4_integration
from plan9_generation_inventory import validate_attempts
from plan9_tasks import active_plan, build_plan, check_current_text_scope, require_sve_execution_plan, task_plan_lock
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def collect(ws, active, plan):
    from plan9_runtime import run_context

    check_current_text_scope(plan)
    require_sve_execution_plan(plan)
    if not plan.get("runtime_context"):
        raise WorkspaceError("A historical plan cannot close this run. Activate a plan bound to target and model evidence.")
    _, runtime = run_context(ws.root, plan["runtime_context"])
    handoff = read_json(verify_ref(ws, plan["handoff"]))
    managed_handoff = handoff.get("schema_version") or handoff.get("cfg") or (ws.root / "asm_graph/cfg.json").is_file()
    if managed_handoff and (not handoff.get("indexed_read_version") or handoff.get("cfg_coverage_version") != 1):
        # A live run may have started with an earlier detector. Keep its plan
        # readable for revision but verify the current CFG inventory before sign-off.
        build_plan(ws, plan, allow_legacy=False)
    from plan9_generation_queue import incomplete_queue
    running = incomplete_queue(ws, active)
    if running and not running["jobs"]:
        return {"status": "pending", "generation": running["status"], "queue": running["queue"],
                "next_action": "check_generation_queue", "pending": [], "errors": running["errors"],
                "reviews": running["reviews"]}
    execution = running or validate_attempts(ws, active, plan)
    stage = stage4_integration(ws, active, plan, execution)
    # A matching model on the command line cannot establish what target the
    # source-producing model saw. A prior measured binary remains historical evidence.
    from plan9_sve_execution import require_measured_model_request

    request_reviews = []
    for job in execution["jobs"]:
        if job["status"] != "generated":
            continue
        try:
            require_measured_model_request(ws, job["receipt"], plan["runtime_context"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            request_reviews.append({**{k: job[k] for k in ("candidate_id", "function_id", "region_id")},
                                    "attempt": job["receipt"], "next_action": "regenerate_with_measured_runtime",
                                    "error": str(exc)})
    if running or execution["status"] not in {"generated", "empty"} or stage["status"] != "ready" or request_reviews:
        result = {"status": "pending", "generation": execution["status"], "errors": stage["errors"],
                  "reviews": [*request_reviews, *stage["reviews"]], "pending": [row for row in stage["jobs"] if row["status"] != "integrated"]}
        if running:
            result["queue"] = running["queue"]
        return result

    # Reconcile Stage 2 independently of the generator's queue. A missing job
    # cannot disappear from the denominator when templates or plans change.
    covered = set()
    completed_loops = set()
    evidence = []
    for row in stage["jobs"]:
        entry = row.get("business_entry", {}).get("entry")
        if not entry:
            raise WorkspaceError("Missing production entry for " + row["function_id"])
        if not row.get("first_entry_receipt") or not row.get("result_tree"):
            raise WorkspaceError("Missing native first-entry differential for " + entry)
        ws.tree(row["result_tree"])
        verify_ref(ws, row["first_entry_receipt"])
        if row.get("route") != "pure_go":
            if not row.get("production_dispatch"):
                raise WorkspaceError("Missing ordinary public-program execution for " + entry)
            verify_ref(ws, row["production_dispatch"])
        if row.get("isa") == "sve" or row["scope"] == "complete_loop":
            if not row.get("comparison"):
                raise WorkspaceError("Missing same-entry activity and timing receipt for " + row["region_id"])
            verify_ref(ws, row["comparison"])
        if row.get("isa") == "sve":
            if row.get("sve_specialist") != plan.get("sve_specialist"):
                raise WorkspaceError("Missing the SVE specialist bound to this Stage 4 plan")
            for region in (row["region_id"], *row.get("satisfied_regions", [])):
                covered.add((row["function_id"], region, entry))
        if row["scope"] == "complete_loop":
            completed_loops.add((row["function_id"], row["region_id"], row["isa"], entry))
        evidence.append({k: row[k] for k in (
            "function_id", "region_id", "template_id", "scope", "isa", "business_entry", "result_tree",
            "first_entry_receipt", "comparison", "production_dispatch", "archive", "attempt", "sve_specialist", "satisfied_regions") if k in row})

    inapplicable = {(row["function_id"], row["region_id"]) for row in execution["reviews"]
                    if row["status"] == "inapplicable" and row.get("isa") == "sve"}
    functions = {row["id"]: row for row in handoff["functions"]}
    for task in plan["tasks"]:
        for function in task["functions"]:
            source = functions[function]
            entries = [e["entry"] for e in task.get("business_entries", []) if function in e["functions"]]
            for item in source.get("sve_regions", []):
                key = function, item["region_id"]
                needed = {"sve", *item.get("required_features", [])}
                if key in inapplicable and needed.intersection(runtime["target"]["unsupported_features"]):
                    continue
                if not entries or any((*key, entry) not in covered for entry in entries):
                    raise WorkspaceError("Stage 2 opportunity lacks a measured production entry: " + " / ".join(key))
            if source.get("loop_candidates"):
                context = {"target_features_known": True, "features": runtime["target"]["features"],
                           "build_context": handoff["build_context"]}
                for loop in opportunities({**source, "context": context}):
                    if loop.get("scope") != "complete_loop":
                        continue
                    key = function, loop["region_id"], loop["isa"]
                    if not entries or any((*key, entry) not in completed_loops for entry in entries):
                        raise WorkspaceError("Stage 2 complete loop lacks its own measured production entry: " + " / ".join(key))
    return {"status": "ready", "active_plan": active, "runtime_context": plan["runtime_context"],
            "handoff": plan["handoff"], "base_commit": plan["base_commit"],
            "jobs": sorted(evidence, key=encoded), "inapplicable": sorted(execution["reviews"], key=encoded)}


def certificate(ws, snapshot, *, create=False):
    if snapshot["status"] != "ready":
        raise WorkspaceError("Stage 4 still has outstanding work")
    digest = hashlib.sha256(encoded(snapshot)).hexdigest()
    path = ws.root / "reports" / "stage4-completion" / (digest + ".json")
    if ws.path(path) != path or path.is_relative_to(ws.repo):
        raise WorkspaceError("Invalid Stage 4 certificate directory")
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"schema_version": 1, "event": "PHASE_4_END", "closed_at": datetime.now(timezone.utc).isoformat(),
                  "evidence": snapshot}
        try:
            write_json(path, record)
        except FileExistsError:
            pass
    if not path.is_file():
        raise WorkspaceError("No Stage 4 completion for the current plan and evidence. Run plan9_stage4.py close.")
    record = read_json(path)
    if (record.get("schema_version") != 1 or record.get("event") != "PHASE_4_END" or record.get("evidence") != snapshot
            or datetime.fromisoformat(record["closed_at"]).utcoffset() is None):
        raise WorkspaceError("Invalid Stage 4 completion record")
    return {"status": "complete", "completion": ref(ws, path), "closed_at": record["closed_at"]}


def require_completion(ws, active, plan):
    return certificate(ws, collect(ws, active, plan))["completion"]


def require_current_protocol(ws):
    """Historical plans are readable; new managed runs must carry the measured context."""
    active, plan = active_plan(ws)
    if active and not plan.get("runtime_context"):
        raise WorkspaceError("Historical plan is read-only. Capture the target/model and activate an updated Stage 4 task plan for its handoff.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("close", "status"))
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    try:
        ws = Workspace(args.work_dir, args.repo)
        with task_plan_lock(ws):
            active, plan = active_plan(ws, required=True)
            snapshot = collect(ws, active, plan)
            result = (certificate(ws, snapshot, create=args.action == "close")
                      if snapshot["status"] == "ready" else snapshot)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        result = {"status": "pending", "reason": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
