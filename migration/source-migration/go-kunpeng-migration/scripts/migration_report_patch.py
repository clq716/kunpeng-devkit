#!/usr/bin/env python3
"""Resolve the patch that Stage 6 may link, using the source scope of the run."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import plan9_patch_gate
from plan9_scan import ASSEMBLY_SUFFIXES, load_routes
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref


GO_TEXT = re.compile(rb"(?m)^\s*TEXT\s+[^\n]*\(SB\)\s*,")


def managed(workspace, base):
    graph = workspace.path("asm_graph")
    if any((graph / name).exists() for name in ("task-plan-active.json", "task-plan.json")):
        return True
    handoff = graph / "task-handoff.json"
    if handoff.exists() and read_json(handoff).get("functions"):
        return True
    if workspace.path("reports/plan9-publication.json").exists():
        return True
    routes = {}
    manifest = graph / "source-routes.json"
    if manifest.exists():
        routes, _ = load_routes(workspace.root, ref(workspace, manifest))
        if any(row["route"] == "plan9" for row in routes.values()):
            return True
    # A partial run may have stopped before creating the plan or route manifest.
    # Detect project Plan 9 sources in the baseline as well as newly introduced TEXT.
    for raw in workspace.git_bytes("ls-tree", "-r", "-z", base).split(b"\0"):
        if not raw:
            continue
        header, name = raw.split(b"\t", 1)
        path = os.fsdecode(name)
        if Path(path).suffix not in ASSEMBLY_SUFFIXES or routes.get(path, {}).get("route") in {"native", "cgo-gas"}:
            continue
        _, kind, oid = header.split()
        if kind == b"blob" and GO_TEXT.search(workspace.git_bytes("cat-file", "blob", oid.decode())):
            return True
    work_files = workspace.git_bytes("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for path in map(os.fsdecode, work_files.split(b"\0")):
        if Path(path).suffix in ASSEMBLY_SUFFIXES and routes.get(path, {}).get("route") not in {"native", "cgo-gas"}:
            source = workspace.repo / path
            if not source.is_symlink() and source.is_file() and GO_TEXT.search(source.read_bytes()):
                return True
    return False


def report_patch(workspace, baseline, paths):
    base = workspace.commit(baseline)
    if managed(workspace, base):
        # The publication check reconstructs the sealed tree and verifies the actual patch.
        result = plan9_patch_gate.report(workspace)
        proposal = read_json(verify_ref(workspace, result["proposal"]))
        if proposal["base_commit"] != base:
            raise WorkspaceError("The published patch belongs to another migration baseline")
        if "performance_policy" in proposal:
            from plan9_optimization_geomean import from_verified_delivery

            verification = read_json(verify_ref(workspace, result["verification"]))
            result["optimization_geomean"] = from_verified_delivery(workspace, proposal, verification)
        return result

    paths = sorted(plan9_patch_gate.check_paths(paths))
    if not paths:
        return {"status": "no_changes"}
    args = ("--literal-pathspecs", "diff", "--no-renames", "--no-ext-diff", "--no-textconv")
    changes = workspace.git_bytes(*args, "--numstat", "-z", base, "--", *paths)
    changed = set()
    for row in changes.split(b"\0"):
        if row:
            added, removed, path = row.split(b"\t", 2)
            if b"-" in (added, removed):
                raise WorkspaceError("Source patch includes a binary: " + os.fsdecode(path))
            changed.add(os.fsdecode(path))
    if changed != set(paths):
        raise WorkspaceError("Check the changed path list and register new source files with git add -N")
    target = workspace.root / "reports" / "migration.patch"
    if workspace.path(target) != target or target.is_relative_to(workspace.repo):
        raise WorkspaceError("Write the report patch inside the independent work directory")
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        patch = Path(temp) / "source.patch"
        patch.write_bytes(workspace.git_bytes(*args, "--full-index", "--no-color", base, "--", *paths))
        checkout = workspace.checkout(workspace.commit_tree(base), Path(temp) / "check")
        workspace.apply_patch(checkout, patch)
        os.replace(patch, target)
    return {"status": "published", "patch": ref(workspace, target)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", required=True, help="Migration baseline commit")
    parser.add_argument("paths", nargs="*", help="Approved source paths for a project outside the Plan 9 workflow")
    args = parser.parse_args()
    try:
        result = report_patch(Workspace(args.work_dir, args.repo), args.base, args.paths)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "unpublished", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
