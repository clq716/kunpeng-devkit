"""Bind a rejected first-entry run to its generated candidate and exact tested tree."""
import json
from pathlib import Path
import re

from plan9_workspace import WorkspaceError, read_json, verify_ref


def checked_failure(ws, spec):
    from plan9_first_entry import named_assembly_body
    from plan9_resources import load_plan
    from plan9_sve_execution import read_attempt

    reference = spec["first_entry_failure"]
    path = verify_ref(ws, reference)
    failed = read_json(path)
    plan_ref = spec["resource_plan"]
    plan = load_plan(ws, verify_ref(ws, plan_ref))
    attempt = read_attempt(ws, spec["generation_attempt"])
    if (path.name != "failure.json" or path.is_relative_to(ws.repo) or failed.get("status") != "failed"
            or failed.get("resource_plan") != plan_ref or attempt.get("resource_plan") != plan_ref
            or attempt["status"] != "generated" or failed["parent_tree"] != plan["parent_tree"]
            or (path.parent / "first-entry.json").exists()):
        raise WorkspaceError("The rejected entry must belong to this actually generated resource revision")
    paths = {name: verify_ref(ws, obj) for name, obj in failed["files"].items()}
    if any(p != path.parent/name or Path(name).name != name for name,p in paths.items()):
        raise WorkspaceError("Retain the original files from the rejected first-entry runner")
    tree = ws.tree(failed["result_tree"])
    delta = ws.git_bytes("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
                         plan["parent_tree"], tree, "--")
    if not delta or paths["tested.patch"].read_bytes() != delta:
        raise WorkspaceError("The tested first-entry patch differs from the rejected tree")
    check_native_failure(paths, failed["error"], plan["first_entry"])
    target = plan["first_entry"]["implementation"]
    symbol = target["symbol"]
    result_body = named_assembly_body(ws.git_bytes("cat-file", "blob", f"{tree}:{target['file']}").decode(),symbol)
    generated = [verify_ref(ws, o) for o in attempt["outputs"] if o["path"].endswith(".s")]
    if len(generated) != 1 or not result_body or named_assembly_body(generated[0].read_text(),symbol) != result_body:
        raise WorkspaceError("Retain the actual generated assembly in the rejected tree")
    return {"first_entry_failure": reference, "generation_attempt": spec["generation_attempt"], "failed_tree":tree}


def check_native_failure(paths, reason, entry):
    error = re.fullmatch(r"First-entry ([a-z][a-z0-9-]*) failed \((-?\d+)\), see (.+)", reason)
    if not error:
        from plan9_first_entry import observed

        log = paths.get("differential.jsonl")
        if log is None:
            raise WorkspaceError("Missing the original named first-entry differential")
        events = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
        name = entry["test"]
        actions = [e.get("Action") for e in events if e.get("Test") == name]
        if (not events or events[-1].get("Action") != "pass" or events[-1].get("Test")
                or actions[:1] != ["run"] or actions[-1:] != ["pass"]):
            raise WorkspaceError("The named differential must have actually run and passed")
        try:
            observed(log, entry)
        except WorkspaceError as exc:
            if str(exc) == reason:
                return
            raise WorkspaceError("The archived differential reproduces a different rejection") from exc
        raise WorkspaceError("The archived differential does not reproduce the rejection")
    if not int(error[2]) or Path(error[3]) not in paths.values() or not Path(error[3]).stat().st_size:
        raise WorkspaceError("The original first-entry command must have failed with a nonempty log")
    raw_log = Path(error[3])
    command_logs = {
        "test": "differential.jsonl", "activation-test": "activation-test.jsonl",
        "activation-debug": "activation-debug.jsonl",
        **{label: label + ".log" for label in ("go-files", "package", "implementation", "asmdecl",
                                               "build", "linked", "frame", "activation-traces")},
    }
    if raw_log.name != command_logs.get(error[1]):
        raise WorkspaceError("The rejected command and its archived diagnostic disagree")
    if raw_log.suffix == ".jsonl":
        events = [json.loads(line) for line in raw_log.read_text().splitlines() if line.strip()]
        if not events or events[-1].get("Action") != "fail":
            raise WorkspaceError("The native test process did not report failure in its archived log")
