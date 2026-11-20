"""Continue an exited OpenCode parent on unfinished Stage 4 work and wait for its next verdict."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from plan9_runtime import (measured_target, model_events, model_gate_dir, model_selector, opencode_binary,
                           provider_failure, run_context)
from plan9_stage4 import certificate, collect, encoded
from plan9_tasks import active_plan, task_plan_lock
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def session_tail(binary, parent, cwd):
    # Sanitized exports redact the directory. Extract only runtime metadata in
    # memory; do not archive or return any user/assistant message bodies.
    command = [binary, "--standalone", "session", "export", parent["session"]]
    result = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if result.returncode:
        raise WorkspaceError("OpenCode could not attest the parent session")
    data = json.loads(result.stdout)
    info = data["info"]
    if info["id"] != parent["session"] or Path(info["location"]["directory"]).resolve() != cwd:
        raise WorkspaceError("Use the working directory and session that started this migration")
    time = info.get("time") or {}
    if (type(time.get("idle")) is not int or type(time.get("busy")) is not int or time["idle"] < time["busy"]):
        raise WorkspaceError("The parent session has not attested an idle state")
    messages = [m for m in data.get("messages", []) if m.get("type") in {"user", "assistant"}]
    last = messages[-1] if messages else {}
    if (last.get("type") != "assistant" or not (last.get("time") or {}).get("completed")
            or model_selector(last.get("model")) != model_selector(parent["model"])
            or info.get("model") and model_selector(info["model"]) != model_selector(parent["model"])):
        raise WorkspaceError("The last completed assistant message must belong to the sealed parent model")
    return {"id": last["id"], "finish": last.get("finish"), "error": (last.get("error") or {}).get("type")}


def verify_exit(binary, parent, cwd, log, exit_file, *, repaired=False, previous_id=None):
    if not log.is_file() or not exit_file.is_file() or exit_file.stat().st_mtime_ns < log.stat().st_mtime_ns:
        raise WorkspaceError("Wait for the launching process to finish and write its exit status after the event log")
    code = int(exit_file.read_text().strip())
    failure = provider_failure(log)
    retry_after_failure = repaired and bool(code or failure)
    if (code or failure) and not retry_after_failure:
        raise WorkspaceError(f"Previous OpenCode process stopped (exit {code}, {failure or 'inspect its log'})")
    tail = session_tail(binary, parent, cwd)
    last_id = None
    for event in model_events(log):
        if event.get("sessionID") == parent["session"]:
            message = event.get("part") or {}
            if message.get("messageID"):
                last_id = message["messageID"]
    if retry_after_failure and not last_id and previous_id == tail["id"]:
        return previous_id  # The rejected request never created a new assistant message.
    if not last_id or tail["id"] != last_id or (
            not retry_after_failure and (tail["error"] or tail["finish"] not in {"stop", "length"})):
        raise WorkspaceError("The exit log does not attest this parent's current completed turn")
    return last_id


def snapshot(ws, runtime):
    with task_plan_lock(ws):
        active, plan = active_plan(ws)
        if not active:
            handoff = ws.path("asm_graph/task-handoff.json")
            if not handoff.is_file() or read_json(handoff).get("runtime_context") != runtime:
                raise WorkspaceError("No Stage 2 handoff bound to this runtime")
            return {"status": "pending", "handoff": ref(ws, handoff), "active_plan": None,
                    "next_action": "activate the Stage 4 task plan for this handoff"}
        if plan.get("runtime_context") != runtime:
            raise WorkspaceError("The active Stage 4 plan uses a different target or model")
        try:
            state = collect(ws, active, plan)
            if state["status"] == "ready":
                return certificate(ws, state, create=True)
        except (KeyError, ValueError, TypeError, OSError) as exc:
            state = {"status": "pending", "reason": str(exc)}
        return {**state, "active_plan": active, "handoff": plan["handoff"]}


def progress(snapshot):
    identity = {k: snapshot[k] for k in ("active_plan", "handoff", "status", "generation", "next_action",
                                          "prepared_plan", "reason") if k in snapshot}
    if "queue" in snapshot:
        identity["queue"] = {key: snapshot["queue"].get(key) for key in ("state", "total", "counts")}
    for field in ("errors", "pending", "reviews"):
        keys = ("task_id", "function_id", "region_id", "scope", "entry", "business_entry", "isa", "status",
                "generation", "next_action", "resource_plan", "result_tree", "production_entry", "first_entry_receipt",
                "comparison", "issue", "error", "message", "regions")
        rows = [{k: row[k] for k in keys if k in row} for row in snapshot.get(field, [])]
        identity[field] = sorted(rows, key=encoded)
    return hashlib.sha256(encoded(identity)).hexdigest()


def resume(args):
    if os.environ.get("PLAN9_SVE_MODEL_CHILD") or os.environ.get("PLAN9_RESUME_CHILD"):
        raise WorkspaceError("A model worker cannot resume its own parent workflow")
    if args.max_turns <= 0:
        raise WorkspaceError("Choose a positive maximum number of continuation turns")
    ws = Workspace(args.work_dir, args.repo)
    runtime, record = run_context(ws.root)
    if measured_target() != record["target"]:
        raise WorkspaceError("Use the captured target machine and SVE vector length")
    parent = record["parent"]
    binary = opencode_binary()
    cwd = args.session_dir.resolve(strict=True)
    directory = ws.path("reports/stage4-resume") / runtime["sha256"]
    if directory.is_relative_to(ws.repo):
        raise WorkspaceError("Keep continuation evidence outside the candidate repository")
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "controller.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkspaceError("Another controller owns this migration session") from exc
        history = sorted(directory.glob("turn-*/request.json"))
        last = history[-1].parent if history else None
        log, exit_path, previous_message = args.after_log, args.exit_file, None
        if last:
            saved = read_json(last / "request.json")
            if (saved["repo"] != ws.relative(ws.repo) or saved["session_dir"] != str(cwd)
                    or saved["runtime_context"] != runtime or saved["parent_session"] != parent["session"]):
                raise WorkspaceError("Reuse the original candidate checkout, runtime and parent session")
            if args.auto and not saved["auto"]:
                raise WorkspaceError("Continue with the parent controller's existing approval mode")
            previous_message = saved["previous_message"]
            log = last / "events.jsonl"
            if (last / "exit").is_file():
                exit_path = last / "exit"
            elif not args.retry or args.after_log.resolve() != log:
                raise WorkspaceError("No recorded child exit. Supply its own events log and an exit file from its waiting launcher after recovery")
        if last and (last / "launch-error.json").is_file():
            if not args.retry or session_tail(binary, parent, cwd)["id"] != previous_message:
                raise WorkspaceError("The continuation could not start. Repair its launcher and retry the unchanged parent")
            previous_id = previous_message
        else:
            previous_id = verify_exit(binary, parent, cwd, log, exit_path, repaired=args.retry, previous_id=previous_message)
        for _ in range(args.max_turns):
            state = snapshot(ws, runtime)
            if state["status"] == "complete":
                return state
            prepared = getattr(args, "prepared_plan", None)
            if prepared:
                path = ws.path(prepared)
                proposal = read_json(path)
                if path.is_relative_to(ws.repo) or not proposal.get("handoff") or not proposal.get("tasks"):
                    raise WorkspaceError("Use a prepared task plan from this migration work directory")
                if proposal.get("parent_plan") == state.get("active_plan"):
                    verify_ref(ws, proposal["handoff"])
                    state["prepared_plan"] = ref(ws, path)
            blocked = model_gate_dir(ws.root, runtime) / "blocked.json"
            if blocked.is_file():
                return {"status": "blocked", "reason": "model_service", "evidence": ref(ws, blocked)}
            key = progress(state)
            if last and read_json(last / "request.json")["progress"] == key and not args.retry:
                return {"status": "pending", "reason": "unchanged_formal_evidence", "last_request": ref(ws, last / "request.json")}
            if session_tail(binary, parent, cwd)["id"] != previous_id:
                raise WorkspaceError("Another turn changed the parent after its exit was checked")
            args.retry = False
            last = directory / f"turn-{len(history) + 1:06d}"
            last.mkdir()
            evidence = last / "state.json"
            write_json(evidence, state)
            request = {"parent_session": parent["session"], "model": parent["model"], "runtime_context": runtime,
                       "previous_message": previous_id, "session_dir": str(cwd), "repo": ws.relative(ws.repo),
                       "state": ref(ws, evidence), "progress": key, "auto": args.auto}
            write_json(last / "request.json", request)
            history.append(last / "request.json")
            prompt = ("Continue the existing authorized migration through Stage 4 in this same session. "
                      "Read the attached current formal status. Work directory: " + str(ws.root) +
                      ". Candidate repository: " + str(ws.repo) + ". Restore missing inputs and execute the pending "
                      "source generation, production integration, differential, actual vector activity and same-entry "
                      "comparisons. For prove_public_dispatch, run the no-overlay external public application against the "
                      "specified resource, tree and entry using plan9_public_dispatch.py. Reuse verified measurements. "
                      "While other slots are generating, consume available generated candidates now. "
                      "Use their pending integration rows and receipts to select work, repair actual failed trials, "
                      "and use a fresh evidence directory for each candidate, revision, tree and attempt. Preserve prior failure logs "
                      "and leave the existing generator running. Waiting for unrelated slots is only necessary when "
                      "none of the available rows can advance. Finish with the normal stage4 close command. Keep original instructions and "
                      "permissions. Stop at Stage 4; report a genuine blocker with its actual log.")
            if state.get("prepared_plan"):
                prompt += (" A task plan for the current revision is prepared at " + str(path) +
                           ". Review its frozen entry drivers and activate it with the normal plan command before generation.")
            command = [binary, "--standalone", "run", "--session", parent["session"], "--model", model_selector(parent["model"]),
                       "--format", "json", *(["--auto"] if args.auto else []), "--file", str(evidence), "--", prompt]
            # Children wait synchronously. Inherit the caller's existing auth/config
            # without persisting secrets, changing permissions, or selecting a new session.
            env = {**os.environ, "PLAN9_PARENT_SESSION_ID": parent["session"], "PLAN9_RESUME_CHILD": "1"}
            with (last / "events.jsonl").open("xb") as out, (last / "stderr.log").open("xb") as err:
                try:
                    result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                            pass_fds=(lock.fileno(),))
                except OSError as exc:
                    write_json(last / "launch-error.json", {"error": str(exc)})
                    (last / "exit").write_text("127\n")
                    raise
            (last / "exit").write_text(str(result.returncode) + "\n")
            previous_id = verify_exit(binary, parent, cwd, last / "events.jsonl", last / "exit")
        final = snapshot(ws, runtime)
        if final["status"] == "complete":
            return final
        return {"status": "pending", "reason": "turn_budget", "last_request": ref(ws, last / "request.json")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--session-dir", required=True, type=Path, help="Original OpenCode parent working directory")
    parser.add_argument("--after-log", required=True, type=Path, help="JSON event log of the exited original parent process")
    parser.add_argument("--exit-file", required=True, type=Path, help="Exit status written by its launcher after waiting")
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--prepared-plan", type=Path, help="Optional prepared Stage 4 revision containing recovered input and driver references")
    parser.add_argument("--retry", action="store_true", help="One additional attempt after repairing unchanged evidence")
    parser.add_argument("--auto", action="store_true", help="Explicitly retain a launcher's already-authorized OpenCode --auto mode")
    args = parser.parse_args()
    try:
        result = resume(args)
    except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError) as exc:
        result = {"status": "blocked", "reason": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
