"""Bind an executed native first entry to the full Go declaration in its tested result tree."""

import hashlib
import json
from pathlib import Path

from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json


def checked_row(workspace, plan, plan_ref, receipt_ref, tree, tests, rows, archived_toolchain=None):
    """Return a derived entry only for the one implementation and differential proven by this receipt."""
    from plan9_first_entry import validate
    from plan9_resources import go_declaration, go_implementation

    first = plan.get("first_entry")
    if not first or not plan.get("task_plan") or not go_implementation(first) or not receipt_ref:
        return None
    task_plan = read_json(verify_ref(workspace, plan["task_plan"]))
    function, = [item["id"] for item in plan["functions"]]
    task = next(task for task in task_plan["tasks"] if task["id"] == plan["task_id"])
    if not isinstance(rows, list):
        raise WorkspaceError("Actual resource-use entries must be an array")
    eligible = [row for row in task.get("business_entries", []) if function in row["functions"]]
    if not eligible:
        if any("business_entry" in item or "first_entry_receipt" in item for item in rows):
            raise WorkspaceError("An actual-use alias requires a frozen business entry")
        return None
    business = (plan.get("regional_sve") or {}).get("entry")
    matches = [item for item in eligible if (item["file"], item["symbol"]) == (first["file"], first["symbol"])
               and (business is None or item["entry"] == business)]
    if len(matches) != 1:
        raise WorkspaceError("The exercised Go method must identify exactly one frozen business entry")
    binding, = matches
    test = first["test"]
    if rows and (len(rows) != 1 or rows[0]["function_id"] != function
                 or (rows[0]["target"]["file"], rows[0]["target"]["symbol"]) != (first["file"], first["symbol"])
                 or test not in rows[0]["differential_tests"]
                 or rows[0].get("business_entry", binding["entry"]) != binding["entry"]
                 or rows[0].get("first_entry_receipt", receipt_ref) != receipt_ref):
        raise WorkspaceError("Explicit actual-use entry differs from the tested method, business entry or differential")
    receipt = read_json(verify_ref(workspace, receipt_ref))
    if (receipt.get("runner") != {"native": True} or
            receipt.get("activation") not in {"direct_call", "cpu_profile", "gdb_after_profile"}):
        if not rows:
            raise WorkspaceError("An empty entry list requires a verified native first-entry call path")
        return None
    validate(workspace, plan, plan_ref, receipt_ref, tree, archived_toolchain)
    if test not in tests:
        raise WorkspaceError("The exercised entry test must be archived with the candidate")
    if public_file := binding.get("source_file"):
        from plan9_entry_location import locate_method
        public_method = ".".join(binding["entry"].split(".")[-2:])
        if "." in first["symbol"] and (public_method != first["symbol"] or Path(public_file).parent != Path(first["file"]).parent):
            actual = locate_method(workspace, tree, public_file, public_method, task_plan["build_context"])
            if actual[:2] != (first["file"], first["symbol"]):
                raise WorkspaceError("The public type alias resolves to a different method in the tested result tree")
    blob = workspace.git_bytes("cat-file", "blob", f"{tree}:{first['file']}").decode()
    declared = first.get("kind") == "assembly_declaration"
    start, body = go_declaration(blob, first["symbol"], external=declared)
    target = {"file": first["file"], "symbol": first["symbol"], "first_line": start,
              "last_line": start + len(body) - 1, "sha256": hashlib.sha256("\n".join(body).encode()).hexdigest()}
    if declared:
        target["kind"] = "assembly_declaration"
    if rows:
        if rows[0]["target"] != target:
            raise WorkspaceError("Explicit entry range or digest differs from the full tested Go method")
        if (binding["entry"] != first["symbol"] and not binding["entry"].endswith("." + first["symbol"])
                and not rows[0].get("business_entry")):
            return {**rows[0], "business_entry": binding["entry"], "first_entry_receipt": receipt_ref}
        return None
    return {"function_id": function, "target": target, "business_entry": binding["entry"],
            "differential_tests": [test], "dispatch_tests": [test], "first_entry_receipt": receipt_ref}


def bind_use(workspace, resources, tree, tests, toolchain=None):
    """Publish a content-addressed projection. Both immutable source references remain independently verifiable."""
    if not resources or "use" not in resources or "first_entry_receipt" not in resources:
        return resources
    from plan9_resources import load_plan
    plan_ref = resources["plan"]
    plan = load_plan(workspace, verify_ref(workspace, plan_ref))
    raw_ref = resources.get("submitted_use", resources["use"])
    use = read_json(verify_ref(workspace, raw_ref))
    if use.get("plan_sha256") != plan_ref["sha256"] or use.get("result_tree") != tree:
        raise WorkspaceError("Actual-use and first-entry evidence must identify the same plan and tree")
    row = checked_row(workspace, plan, plan_ref, resources["first_entry_receipt"], tree, tests,
                      use.get("entries", []), toolchain)
    if not row:
        if "submitted_use" in resources:
            raise WorkspaceError("Derived actual use cannot replace an explicit or unproven entry")
        return resources
    value = {**use, "entries": [row]}
    if "submitted_use" in resources:
        if read_json(verify_ref(workspace, resources["use"])) != value:
            raise WorkspaceError("Archived derived actual use differs from its submitted use and first-entry evidence")
        return resources
    digest = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    folder = workspace.path("reports/plan9-entry-uses")
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / (digest + ".json")
    try:
        write_json(path, value)
    except FileExistsError:
        if read_json(path) != value:
            raise WorkspaceError("Conflicting archived first-entry resource-use projection")
    return {**resources, "submitted_use": raw_ref, "use": ref(workspace, path)}
