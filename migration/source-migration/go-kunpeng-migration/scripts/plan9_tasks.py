#!/usr/bin/env python3
"""Record the static Plan 9 handoff and validate migration task batches."""

import argparse
import hashlib
import json
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath
import re

from plan9_region_scope import direct_symbol_index, function_scope, incomplete_namespaces, resolve_symbol
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


ARCHITECTURES = {"amd64", "arm64"}
DEPENDENCIES = {"stable", "requires", "together", "unknown"}
TASK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
PLAN_PATH = Path("asm_graph/task-plan.json")


def require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"Expected nonempty {label}")
    return value


def entries(value, label):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise WorkspaceError(f"Expected an array of {label} objects")
    return value


def index(value, label, key="id"):
    items = entries(value, label)
    result = {}
    for item in items:
        identifier = require_text(item.get(key), f"{label} {key}")
        if identifier in result:
            raise WorkspaceError(f"Duplicate {label} {key}: {identifier}")
        result[identifier] = item
    return result


def strings(value, label):
    if not isinstance(value, list):
        raise WorkspaceError(f"Expected an array of {label}")
    for text in value:
        require_text(text, label)
    if len(set(value)) != len(value):
        raise WorkspaceError(f"Duplicate {label}")
    return value


def relative_file(value):
    path = PurePosixPath(require_text(value, "relative file path"))
    if path.is_absolute() or str(path) != value or path == PurePosixPath(".") or ".." in path.parts:
        raise WorkspaceError(f"Expected a normalized project-relative file path: {value}")
    return value


def within(root, value):
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise WorkspaceError(f"Path is outside {root}: {value}")
    return path


def build_context(value, *, locked=False):
    if not isinstance(value, dict):
        raise WorkspaceError("Expected a build context object")
    require_text(value.get("goos"), "GOOS")
    arches = strings(value.get("goarches"), "GOARCH")
    if not arches or set(arches) - ARCHITECTURES:
        raise WorkspaceError("Build context needs supported GOARCH values")
    strings(value.get("tags"), "build tag")
    require_text(value.get("evidence"), "build context evidence or static limitation")
    if locked and not Path(require_text(value.get("go"), "locked Go path")).is_absolute():
        raise WorkspaceError("Use the absolute path to the locked project Go")
    return value


def source_record(project, item, digests, *, expected=None):
    file = relative_file(item.get("file"))
    symbol = require_text(item.get("symbol"), "source symbol")
    arch = item.get("goarch")
    if arch not in ARCHITECTURES or PurePosixPath(file).suffix != ".s":
        raise WorkspaceError(f"Expected a selected ordinary Plan 9 .s file and architecture: {file}")
    if file not in digests:
        digests[file] = sha256_file(within(project, file))
    digest = digests[file]
    if expected is not None and digest != expected:
        raise WorkspaceError(f"CFG source digest is stale: {file}")
    return {"id": item["id"], "file": file, "symbol": symbol, "goarch": arch, "source_sha256": digest}


def cfg_hints(project, cfg):
    if cfg.get("status") not in {"complete", "partial"}:
        raise WorkspaceError("Expected a complete or partial Stage 2 CFG")
    all_functions = index(cfg.get("functions") or [], "CFG function")
    diagnostics = defaultdict(list)
    for item in entries(cfg.get("diagnostics") or [], "CFG diagnostic"):
        diagnostics[item.get("file")].append(item)
    symbols = direct_symbol_index(all_functions)
    incomplete = incomplete_namespaces(diagnostics)
    expected = cfg.get("source_sha256", {})
    functions, calls, digests = [], [], {}
    local = {key for key, item in all_functions.items() if not PurePosixPath(item["file"]).is_absolute()}
    for key, item in all_functions.items():
        if key not in local:
            continue
        if item["file"] not in expected:
            raise WorkspaceError(f"CFG has no source digest for {item['file']}")
        record = source_record(project, {**item, "symbol": item["name"]}, digests, expected=expected[item["file"]])
        scope = function_scope(item, [])
        record["blocks"] = len(scope["blocks"])
        record["instructions"] = sum(len(block["instructions"]) for block in scope["blocks"])
        functions.append(record)
        for edge in scope["edges"]:
            if edge.get("target_kind") == "symbol":
                resolution = resolve_symbol(item, edge, symbols, incomplete)
            elif edge.get("unresolved_reason"):
                resolution = {"unresolved_reason": edge["unresolved_reason"]}
            else:
                continue
            target = resolution.get("to_function")
            reason = resolution.get("unresolved_reason")
            if target and target not in local:
                reason = "target-outside-main-project"
            index_number = len(calls) + 1
            calls.append({"id": f"cfg-{index_number}", "from": key, "to": target if target in local else None,
                          "kind": "unknown", "edge_kind": edge["kind"], "target": edge.get("target"),
                          "line": edge.get("line"), "reason": reason,
                          "evidence": f"{item['file']}:{edge.get('line', item['line'])} {edge['kind']}"})
    return functions, calls


def validate_dependency(item, functions):
    if item.get("from") not in functions or item.get("kind") not in DEPENDENCIES:
        raise WorkspaceError(f"Invalid dependency source or kind: {item['id']}")
    if item.get("to") not in functions and not (item.get("to") is None and item["kind"] in {"stable", "unknown"}):
        raise WorkspaceError(f"Unknown dependency target: {item['id']}")
    require_text(item.get("evidence"), f"dependency evidence for {item['id']}")


def create_handoff(work_dir, project_root, cfg_path, hints_path, output):
    root = Path(work_dir).resolve(strict=True)
    project = Path(project_root).resolve(strict=True)
    if project.is_relative_to(root) or root.is_relative_to(project):
        raise WorkspaceError("Stage 2 requires disjoint work and original project directories")
    hints = read_json(within(root, hints_path))
    context = build_context(hints.get("build_context"))
    cfg_ref, cfg_status, cfg_diagnostics = None, "unavailable", []
    if cfg_path:
        path = within(root, cfg_path)
        checksum = sha256_file(path)
        cfg = read_json(path)
        functions, dependencies = cfg_hints(project, cfg)
        if sha256_file(path) != checksum:
            raise WorkspaceError("CFG changed while preparing the handoff")
        cfg_ref = {"path": path.relative_to(root).as_posix(), "sha256": checksum}
        cfg_status = cfg["status"]
        cfg_diagnostics = cfg.get("diagnostics") or []
    else:
        require_text(hints.get("cfg_gap"), "reason the CFG is unavailable")
        functions, dependencies = [], []
    digests = {item["file"]: item["source_sha256"] for item in functions}
    for item in entries(hints.get("manual_functions", []), "manual function"):
        require_text(item.get("evidence"), "manual function source evidence")
        functions.append({**source_record(project, item, digests), "evidence": item["evidence"]})
    known = index(functions, "handoff function")
    if {function["goarch"] for function in functions} - set(context["goarches"]):
        raise WorkspaceError("Stage 2 build context omits a selected source architecture")
    if len({(f["file"], f["goarch"], f["symbol"]) for f in functions}) != len(functions):
        raise WorkspaceError("Duplicate source function in the Stage 2 handoff")
    dependencies.extend(entries(hints.get("dependencies", []), "Go or shared-contract dependency"))
    for item in index(dependencies, "handoff dependency").values():
        validate_dependency(item, known)
    groups = index(hints.get("groups", []), "suggested group")
    for item in groups.values():
        members = strings(item.get("functions"), "suggested group member")
        if not members or set(members) - known.keys():
            raise WorkspaceError(f"Unknown or empty suggested group: {item['id']}")
        require_text(item.get("reason"), "reason for suggested grouping")
    result = {"schema_version": 1, "cfg": cfg_ref, "cfg_status": cfg_status, "cfg_diagnostics": cfg_diagnostics,
              "cfg_gap": hints.get("cfg_gap"), "build_context": context, "functions": functions,
              "groups": list(groups.values()), "dependencies": dependencies}
    path = within(root, output)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, result)
    return {"status": "recorded", "handoff": {"path": path.relative_to(root).as_posix(), "sha256": sha256_file(path)}}


def load_functions(workspace, handoff, base):
    cfg_ref = handoff.get("cfg")
    if cfg_ref:
        check_artifact(workspace, cfg_ref)
    functions = index(handoff.get("functions"), "handoff function")
    checked, files = {}, {}
    for key, item in functions.items():
        file = relative_file(item["file"])
        if file not in files:
            source = workspace.git_bytes("cat-file", "blob", f"{base}:{file}")
            # Git may store LF while the Stage 2 worktree used CRLF.
            normalized = source.replace(b"\r\n", b"\n")
            baseline = hashlib.sha256(source).hexdigest()
            variants = {hashlib.sha256(data).hexdigest() for data in (normalized, normalized.replace(b"\n", b"\r\n"))}
            files[file] = (baseline, variants | {baseline})
        baseline_digest, variants = files[file]
        if item.get("source_sha256") not in variants:
            raise WorkspaceError(f"Stage 2 source digest does not match the migration base: {file}")
        checked[key] = {**item, "base_sha256": baseline_digest}
    return checked


def check_artifact(workspace, reference):
    path = verify_ref(workspace, reference)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep task evidence outside the candidate repository")
    return path


def validate_scan(workspace, scan, base):
    if scan.get("base_commit") != base or type(scan.get("exit_code")) is not int or scan["exit_code"] != 0:
        raise WorkspaceError("Stage 4 needs a successful DevKit scan for this migration base")
    for field in ("log", "report"):
        if not check_artifact(workspace, scan[field]).stat().st_size:
            raise WorkspaceError(f"DevKit scan {field} is empty")
    if scan["log"]["path"] == scan["report"]["path"]:
        raise WorkspaceError("DevKit log and report must be distinct artifacts")


def task_batches(prerequisites, serial):
    schedule = TopologicalSorter(prerequisites)
    try:
        schedule.prepare()
    except CycleError as exc:
        cycle = " → ".join(exc.args[1])
        raise WorkspaceError(f"Dependency cycle between tasks ({cycle}); group cyclic functions in one task") from exc
    batches, ready = [], set()
    while schedule.is_active():
        ready.update(schedule.get_ready())
        batch = sorted(ready - serial) or [min(ready)]
        batches.append(batch)
        ready.difference_update(batch)
        schedule.done(*batch)
    return batches


def build_plan(workspace, spec):
    if spec.get("schema_version") != 1:
        raise WorkspaceError("Expected task plan schema_version=1")
    base = workspace.commit(spec["base_commit"])
    handoff = read_json(check_artifact(workspace, spec["handoff"]))
    if handoff.get("schema_version") != 1:
        raise WorkspaceError("Expected handoff schema_version=1")
    functions = load_functions(workspace, handoff, base)
    validate_scan(workspace, spec["scan"], base)
    context = build_context(spec.get("build_context"), locked=True)
    if handoff.get("cfg_status") != "complete":
        require_text(spec.get("scope_review"), "Stage 4 source review of the incomplete or missing CFG")
    static_context = build_context(handoff.get("build_context"))
    if (context["goos"] != static_context["goos"] or set(context["tags"]) != set(static_context["tags"])
            or set(static_context["goarches"]) - set(context["goarches"])):
        require_text(spec.get("scope_review"), "Stage 4 source review of the changed build context")
    tasks = index(spec.get("tasks"), "task")
    exclusions = index(spec.get("excluded", []), "excluded function", "function")
    owners, writes, prerequisites, serial = {}, {}, {}, set()
    for key, task in tasks.items():
        if not TASK_ID.fullmatch(key):
            raise WorkspaceError(f"Invalid task ID: {key}")
        members = strings(task.get("functions"), "task function")
        paths = strings(task.get("write_paths"), "task write path")
        prerequisites[key] = set(strings(task.get("depends_on", []), "task prerequisite"))
        if key in prerequisites[key] or prerequisites[key] - tasks.keys():
            raise WorkspaceError(f"Invalid prerequisites for task {key}")
        if task.get("serial_reason") is not None:
            require_text(task["serial_reason"], "reason to run task alone")
            serial.add(key)
        if not members and not paths:
            raise WorkspaceError(f"Task must own a function or a public change: {key}")
        for member in members:
            if member not in functions or member in owners or member in exclusions:
                raise WorkspaceError(f"Invalid, excluded, or multiply assigned function: {member}")
            owners[member] = key
        for path in paths:
            relative_file(path)
            if path in writes:
                raise WorkspaceError(f"Shared write path {path}; assign one owner or group the tasks")
            writes[path] = key
    for member, exclusion in exclusions.items():
        if member not in functions:
            raise WorkspaceError(f"Unknown excluded function: {member}")
        require_text(exclusion.get("reason"), "function exclusion reason")
    missing = functions.keys() - owners.keys() - exclusions.keys()
    if missing:
        raise WorkspaceError(f"Functions require a task or exclusion: {', '.join(sorted(missing))}")

    previous = index(handoff.get("dependencies", []), "handoff dependency")
    reviews = index(spec.get("dependency_reviews", []), "dependency review")
    unknowns = []
    for key in sorted(previous.keys() | reviews.keys()):
        old = previous.get(key, {})
        review = reviews.get(key, {})
        if any(field in old and field in review and old[field] is not None and old[field] != review[field]
               for field in ("from", "to")):
            raise WorkspaceError(f"Dependency review changed a known endpoint: {key}")
        if review:
            require_text(review.get("evidence"), f"review evidence for {key}")
        dependency = {**old, **review}
        validate_dependency(dependency, functions)
        consumer, producer = owners.get(dependency["from"]), owners.get(dependency.get("to"))
        if consumer is None or dependency["kind"] == "stable":
            continue
        if dependency["kind"] == "unknown":
            if producer != consumer and consumer not in serial:
                raise WorkspaceError(f"Review dependency {key} or record why task {consumer} must run alone")
            if producer and producer != consumer and producer not in serial:
                raise WorkspaceError(f"Review dependency {key} or record why task {producer} must run alone")
            unknowns.append(dependency)
        elif producer != consumer:
            if dependency["kind"] == "together" or not producer:
                raise WorkspaceError(f"Dependency {key} requires a common task or an in-scope prerequisite")
            prerequisites[consumer].add(producer)

    batches = task_batches(prerequisites, serial)
    inputs = {key: spec[key] for key in ("schema_version", "base_commit", "handoff", "scan", "build_context", "tasks")}
    inputs.update({"excluded": list(exclusions.values()), "dependency_reviews": list(reviews.values()),
                   "scope_review": spec.get("scope_review")})
    return {**inputs, "base_tree": workspace.commit_tree(base), "build_context": context, "cfg": handoff.get("cfg"),
            "functions": list(functions.values()), "prerequisites": {key: sorted(value) for key, value in prerequisites.items()},
            "batches": batches, "unresolved_dependencies": unknowns}


def validate_plan(workspace, plan_path):
    """Verify the archived plan and its references, returning the verified document."""
    path = workspace.path(plan_path)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the task plan outside the candidate repository")
    saved = read_json(path)
    if saved != build_plan(workspace, saved):
        raise WorkspaceError("Task plan differs from its current evidence or calculated batches")
    return saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    handoff = commands.add_parser("handoff", help="Freeze Stage 2 static task hints")
    handoff.add_argument("--project-root", required=True, type=Path)
    handoff.add_argument("--cfg", type=Path)
    handoff.add_argument("--hints", required=True, type=Path)
    handoff.add_argument("--output", required=True, type=Path)
    plan = commands.add_parser("plan", help="Validate and freeze the Stage 4 task plan")
    check = commands.add_parser("check", help="Revalidate the Stage 4 task plan")
    for command in (plan, check):
        command.add_argument("--repo", required=True, type=Path)
    plan.add_argument("--spec", required=True, type=Path)
    plan.add_argument("--output", default=PLAN_PATH, type=Path)
    check.add_argument("--plan", default=PLAN_PATH, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "handoff":
            result = create_handoff(args.work_dir, args.project_root, args.cfg, args.hints, args.output)
        else:
            workspace = Workspace(args.work_dir, args.repo)
            if args.command == "plan":
                path = workspace.fresh_path(args.output)
                if path.is_relative_to(workspace.repo):
                    raise WorkspaceError("Keep the task plan outside the candidate repository")
                value = build_plan(workspace, read_json(workspace.path(args.spec)))
                path.parent.mkdir(parents=True, exist_ok=True)
                write_json(path, value)
            else:
                path = args.plan
                value = validate_plan(workspace, path)
            result = {"status": "planned" if args.command == "plan" else "verified",
                      "plan": ref(workspace, path), "batches": value["batches"]}
        print(json.dumps(result, ensure_ascii=False))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
