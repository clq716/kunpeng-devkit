"""Freeze the complete generation inventory, then run its independent jobs while the caller integrates outputs."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread

from plan9_runtime import model_gate_dir
from plan9_sve_execution import execute_scheduled, root_directory
from plan9_generation_inventory import process, validate_attempts
from plan9_tasks import ACTIVE_PLAN_PATH
from plan9_templates import Plan9Error
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def publish(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        write_json(staged, data)
        os.replace(staged, path)


def current(ws, active):
    return read_json(ws.path(ACTIVE_PLAN_PATH))["plan"] == active


def summarize(state):
    """An advisory planning snapshot. Only fresh receipt validation can finish generation."""
    slots = state.get("slots", [])
    jobs = [r["result"] for r in slots if "result" in r]
    reviews = list(state.get("reviews", []))
    errors = list(state.get("errors", []))
    for r in slots:
        if "error" in r:
            errors.append({"task_id": r["task_id"], "resource_plan": r["resource_plan"], **r["error"]})
        if "result" not in r:
            reviews.append({key: r[key] for key in ("task_id","function_id","region_id","scope","isa","entry","resource_plan")} |
                           {"status": r["status"], "next_action": "check_generation_queue"})
    counts = {}
    for r in slots:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"status": "generation_pending", "jobs": jobs, "errors": errors, "reviews": reviews,
            "inspections": state.get("inspections", []),
            "queue": {"state": state["phase"], "task_plan":state["active"], "manifest":state.get("manifest"),
                      "total": len(slots) if state.get("manifest") else None, "counts": counts, "log": state["log"]}}


def current_view(ws, state):
    """Keep the worker snapshot intact while reporting independently repaired resources for the same slot."""
    from plan9_generation_inventory import frozen_observation
    from plan9_resources import catalog_identity
    from plan9_sve_execution import MissingAttempt, confirmed_targets, execute_plan, registered_inspections

    snapshot = summarize(state)
    changed = []
    for slot in state.get("slots", []):
        original_ref = slot.get("resource_plan") or {}
        path = ws.path(original_ref["path"])
        if not path.stem.isdecimal() or not path.with_name(str(int(path.stem) + 1) + ".json").is_file():
            continue
        candidates = [p for p in path.parent.glob("*.json") if p.stem.isdecimal() and int(p.stem) > int(path.stem)]
        original = read_json(verify_ref(ws, original_ref))
        for newer in sorted(candidates, key=lambda p: int(p.stem), reverse=True):
            updated = read_json(newer)
            direction = updated.get("regional_sve", {})
            if (updated.get("task_plan") != state["active"] or updated.get("candidate_id") != slot["candidate_id"]
                    or (direction.get("function_id"), direction.get("region_id"), direction.get("entry"))
                    != (slot["function_id"], slot["region_id"], slot["entry"])
                    or updated.get("task_id") != slot["task_id"]):
                continue
            if (slot.get("result") or {}).get("resource_plan") != ref(ws, newer):
                changed.append((slot, original, newer, updated))
            break
    if not changed:
        return snapshot
    catalog = catalog_identity()
    registered = [(r, i) for r, i in registered_inspections(ws, state["active"]) if i["catalog"] == catalog]
    anchors = {(r["path"], r["sha256"]): i for r, i in registered}
    confirmed = confirmed_targets(registered)
    revisions = []
    for slot, original, path, updated in changed:
        newer_ref = ref(ws,path)
        original_ref = slot["resource_plan"]
        snapshot["reviews"] = [r for r in snapshot["reviews"] if r.get("resource_plan") != original_ref]
        snapshot["errors"] = [r for r in snapshot["errors"] if r.get("resource_plan") != original_ref]
        snapshot["jobs"] = [j for j in snapshot["jobs"] if j.get("candidate_id") != slot["candidate_id"]]
        identity = {k: slot[k] for k in ("task_id","function_id","region_id","scope","isa","entry")}
        status = {"candidate_id": slot["candidate_id"], "scheduled": original_ref, "current": newer_ref}
        try:
            target = read_json(verify_ref(ws, original["inspection"]))
            observed = frozen_observation(updated, anchors, target)
            if not observed:
                raise WorkspaceError("Reinspect this resource against the active target, catalog and registration")
            job = execute_plan(ws, newer_ref, execute=False, confirmed=confirmed)
            if observed[2].get("satisfied_regions"):
                job["satisfied_regions"] = sorted(observed[2]["satisfied_regions"])
            snapshot["jobs"].append(job)
            status["status"] = job["status"]
        except MissingAttempt:
            status["status"] = "awaiting_generation"
            snapshot["reviews"].append({**identity,"resource_plan":newer_ref,"status":status["status"],
                                        "next_action":"resume_scheduled_generation"})
        except (KeyError, OSError, TypeError, ValueError, Plan9Error) as error:
            status["status"] = "awaiting_review"
            snapshot["reviews"].append({**identity,"resource_plan":newer_ref,"status":status["status"],
                                        "next_action":"review_frozen_revision","error":str(error)})
        revisions.append(status)
    snapshot["queue"]["current_revisions"] = revisions
    return snapshot


def incomplete_queue(ws, active):
    directory = root_directory(ws, active) / "queue"
    pointer = directory / "latest.json"
    if not pointer.exists():
        return None
    state = read_json(ws.path(read_json(pointer)["state"]))
    if state["active"] != active:
        raise WorkspaceError("Generation queue belongs to another task plan")
    if state["phase"] == "drained":
        return None
    with (directory / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            state["phase"] = "interrupted"
    return current_view(ws, state)


def run(ws, active, statepath, state, *, workers, retry):
    plan = read_json(verify_ref(ws, active))
    prepared = process(ws, active, plan, execute=True, prepare_only=True)
    if not current(ws, active):
        raise WorkspaceError("The generation plan was superseded during preparation")
    manifest = statepath.parent / (statepath.name + ".manifest")
    write_json(manifest, {"task_plan": active, "runtime_context": plan["runtime_context"], **prepared})
    slots = [dict(row) for row in prepared["jobs"]]
    state.update(slots=slots, phase="running", manifest=ref(ws, manifest), reviews=prepared["reviews"],
                 inspections=prepared["inspections"], errors=prepared["errors"])
    publish(statepath, state)
    gate = model_gate_dir(ws.root, plan["runtime_context"]) / "blocked.json"
    iterator = iter(slots)
    outstanding = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            if not current(ws, active):
                state["phase"] = "superseded"
            if state["phase"] != "superseded":
                while len(outstanding) < workers:
                    row = next(iterator, None)
                    if row is None:
                        break
                    if row["model"] and gate.is_file():
                        row["status"] = "waiting_for_model_service"
                        continue
                    row["status"] = "running"
                    outstanding[pool.submit(execute_scheduled, ws, active, plan, row, retry=retry)] = row
            publish(statepath, state)
            if not outstanding:
                break
            finished, _ = wait(outstanding, return_when=FIRST_COMPLETED)
            for future in finished:
                row = outstanding.pop(future)
                try:
                    result = future.result()
                    row.update(result=result, status=result["status"])
                except (OSError, ValueError, TypeError, KeyError, Plan9Error, subprocess.SubprocessError) as exc:
                    log = statepath.parent / (statepath.name + ".error-" + row["resource_plan"]["sha256"])
                    log.write_text(str(exc) + "\n", encoding="utf-8")
                    row.update(status="generation_error", error={"message": str(exc), "log": ref(ws, log)})
            # Publish finished receipts before a newly freed worker takes the next job.
            publish(statepath, state)
    if not current(ws, active):
        state["phase"] = "superseded"
    elif state["phase"] != "superseded":
        state["phase"] = "drained"
    publish(statepath, state)


def background(ws, active, plan, *, retry=False, workers=3):
    """Launch one ordinary detached process per active plan, or observe the existing worker."""
    if workers not in range(1, 4):
        raise WorkspaceError("Use one to three concurrent generation jobs")
    if not plan.get("runtime_context") or os.environ.get("PLAN9_SVE_MODEL_CHILD"):
        raise WorkspaceError("The bound parent session must start background generation")
    directory = root_directory(ws, active) / "queue"
    directory.mkdir(parents=True, exist_ok=True)
    pointer = directory / "latest.json"
    with (directory / "launch.lock").open("a") as launch, (directory / "worker.lock").open("a") as worker:
        fcntl.flock(launch, fcntl.LOCK_EX)
        if not current(ws, active):
            raise WorkspaceError("This generation queue has been superseded")
        statepath = ws.path(read_json(pointer)["state"]) if pointer.exists() else None
        try:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return current_view(ws, read_json(statepath))
        if statepath and read_json(statepath)["phase"] == "drained" and not retry:
            prior = validate_attempts(ws, active, plan)
            blocked = (model_gate_dir(ws.root, plan["runtime_context"]) / "blocked.json").exists()
            if blocked or not any(r["status"] in {"awaiting_generation","awaiting_resource_plan"} for r in prior["reviews"]):
                return prior
        run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=directory))
        statepath, logfile = run_dir / "state.json", run_dir / "worker.log"
        state = {"phase":"preparing", "active":active, "log": ws.relative(logfile)}
        publish(statepath, state)
        publish(pointer, {"state":ws.relative(statepath)})
        command = [sys.executable, "-B", str(Path(__file__).resolve()), str(ws.root), str(ws.repo), str(statepath),
                   str(workers), str(int(retry)), str(worker.fileno())]
        with logfile.open("xb") as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                       pass_fds=(worker.fileno(),), start_new_session=True, cwd=ws.root)
            Thread(target=process.wait, daemon=True).start()
    return summarize(state)


if __name__ == "__main__":
    # Inherit the already-owned lock across exec, with no window for a second launch.
    ws = Workspace(sys.argv[1], sys.argv[2])
    path = ws.path(sys.argv[3])
    state = read_json(path)
    try:
        run(ws, state["active"], path, state, workers=int(sys.argv[4]), retry=bool(int(sys.argv[5])))
    except Exception as exc:
        state.update(phase="interrupted", errors=[*state.get("errors", []), {"message": str(exc), "log": state["log"]}])
        publish(path, state)
        raise
    finally:
        os.close(int(sys.argv[6]))
