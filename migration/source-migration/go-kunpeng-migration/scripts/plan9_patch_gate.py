#!/usr/bin/env python3
"""Reconstruct and publish a verified main-project Plan 9 delivery."""

import argparse
import json
import os
from pathlib import PurePosixPath
import sys
import tempfile

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import plan9_resources as resources
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


BUILD_KINDS = {"amd64_build", "arm64_build"}
CANDIDATE_KINDS = {"differential", "dispatch", "coverage", "performance"}
CHECK_KINDS = BUILD_KINDS | CANDIDATE_KINDS | {"fallback", "asmdecl", "specialty"}


def candidate_key(entry):
    candidate_id, revision = entry["candidate_id"], entry["revision"]
    if (not isinstance(candidate_id, str) or not candidate_id or
            any(not char.isascii() or not (char.isalnum() or char in "-_.") for char in candidate_id) or
            candidate_id in {".", ".."} or type(revision) is not int or revision < 1):
        raise WorkspaceError("Invalid candidate_id or revision")
    return candidate_id, revision


def required_checks(entries, selected, excluded):
    ids, kinds, covered = set(), set(), set()
    differential_tests = {key: set() for key in selected}
    removed = {name for name, _ in excluded} - {name for name, _ in selected}
    fallback = set()
    for entry in entries:
        check_id, kind = entry["id"], entry["kind"]
        if not isinstance(check_id, str) or not check_id.strip() or check_id in ids:
            raise WorkspaceError("Missing or duplicate required check id")
        if kind not in CHECK_KINDS:
            raise WorkspaceError(f"Unsupported required check kind: {kind}")
        ids.add(check_id)
        kinds.add(kind)
        if kind in {"differential", "dispatch", "fallback", "specialty"}:
            tests = entry["tests"]
            if (not isinstance(tests, list) or not tests or
                    any(not isinstance(test, str) or not test.startswith("Test") for test in tests) or
                    len(tests) != len(set(tests))):
                raise WorkspaceError(f"Expected distinct named Go tests for check {check_id}")
        if kind == "fallback" and "candidate_id" in entry:
            if entry["candidate_id"] not in removed:
                raise WorkspaceError(f"Check {check_id} does not refer to a withdrawn candidate")
            fallback.add(entry["candidate_id"])
        elif kind in CANDIDATE_KINDS or "candidate_id" in entry or "revision" in entry:
            key = candidate_key(entry)
            if key not in selected:
                raise WorkspaceError(f"Check {check_id} does not refer to a selected candidate revision")
            covered.add((key, kind))
            if kind == "differential":
                differential_tests[key].update(entry["tests"])

    missing = BUILD_KINDS - kinds
    if selected and "asmdecl" not in kinds:
        missing.add("asmdecl")
    if missing:
        raise WorkspaceError("Missing required check kinds: " + ", ".join(sorted(missing)))
    if removed - fallback:
        raise WorkspaceError("Missing fallback checks for: " + ", ".join(sorted(removed - fallback)))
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
    return key, replay


def selection_proposal(workspace, selection_ref, checkout, *, require_resources=False):
    selection = read_json(verify_ref(workspace, selection_ref))
    if selection["schema_version"] != 1:
        raise WorkspaceError("Expected selection schema_version=1")
    base_commit = workspace.commit(selection["base_commit"])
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

    excluded = set()
    for item in selection["excluded"]:
        key = candidate_key(item)
        if key in selected or key in excluded:
            raise WorkspaceError(f"Candidate {key[0]} revision {key[1]} is also selected or already excluded")
        if not isinstance(item["reason"], str) or not item["reason"].strip():
            raise WorkspaceError(f"Missing exclusion reason for {key[0]} revision {key[1]}")
        if "evidence" in item:
            verify_ref(workspace, item["evidence"])
        excluded.add(key)

    patches = []
    for name, unit, common in units:
        if workspace.tree(unit["parent_tree"]) != current:
            raise WorkspaceError(f"Parent tree mismatch for {name}; prepare a new integrated revision")
        after = workspace.tree(unit["result_tree"])
        if common:
            check_common_assembly(workspace, current, after, unit.get("native_assembly", []))
        current = after
        patches.append((name, verify_ref(workspace, unit["patch"]), current))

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
        "required_checks": required_checks(selection["required_checks"], selected, excluded),
    }
    resource_report = resources.delivery_resources(workspace, selection, selected, required=require_resources)
    if resource_report is not None:
        proposal["resource_usage"] = resource_report
    return proposal, patches


def check_common_assembly(workspace, before, after, declarations):
    paths = workspace.git_bytes(
        "diff", "--name-only", "-z", "--diff-filter=ADMT", "--no-renames",
        before, after, "--",
    )
    assembly = {os.fsdecode(path) for path in paths.split(b"\0") if path.endswith(b".s")}
    native = set()
    for entry in declarations:
        verify_ref(workspace, entry["evidence"])
        native.add(entry["path"])
    missing = assembly - native
    if missing:
        raise WorkspaceError("Assembly changes require a candidate archive or Native evidence: "
                             + ", ".join(sorted(missing)))
    if native - assembly:
        raise WorkspaceError("Native declarations must refer to assembly changed by this common patch")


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
    for key in excluded.keys() - found:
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


def prepare(workspace, args):
    destination = workspace.fresh_path(args.output)
    proposal_path = workspace.fresh_path(destination.with_name(destination.name + ".proposal.json"))
    proposal, patches = selection_proposal(workspace, ref(workspace, args.selection), destination,
                                         require_resources=getattr(args, "require_resources", False))
    verify_exclusions(workspace, proposal)
    reconstruct(workspace, proposal, patches, destination)
    write_json(proposal_path, proposal)
    return {
        "status": "prepared",
        "proposal": ref(workspace, proposal_path),
        "checkout": proposal["checkout"],
        "result_tree": proposal["result_tree"],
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
    # The same receipt validator is used during verification and at the final boundary.
    from plan9_verify import validate_receipt

    proposal_path = workspace.path(args.proposal)
    proposal_ref = ref(workspace, proposal_path)
    verification_ref = ref(workspace, args.verification)
    saved = read_json(proposal_path)
    proposal, patches = selection_proposal(
        workspace, saved["selection"], workspace.path(saved["checkout"]),
        require_resources=getattr(args, "require_resources", False),
    )
    if saved != proposal:
        raise WorkspaceError("Proposal no longer matches the original selection and replay archives")
    verify_exclusions(workspace, proposal)
    check_checkout(workspace, proposal)
    validate_receipt(workspace, proposal_path, verify_ref(workspace, verification_ref))
    reports = workspace.root / "reports"
    target = reports / "migration.patch"
    if workspace.path(reports) != reports or target.is_symlink():
        raise WorkspaceError("The patch must be published directly in the work directory's reports directory")
    reports.mkdir(exist_ok=True)
    resource_summary = reports / "plan9-resource-usage.md"
    if resource_summary.is_symlink():
        raise WorkspaceError("Resource summary cannot be a symbolic link")
    resource_report = proposal.get("resource_usage")
    with tempfile.TemporaryDirectory(prefix=".plan9-publish-", dir=target.parent) as tmp:
        scratch = workspace.path(tmp)
        reconstructed = reconstruct(workspace, proposal, patches, scratch / "delivery")
        if resource_report is not None:
            staged_summary = scratch / resource_summary.name
            staged_summary.write_text(resources.render_summary(resource_report), encoding="utf-8")
        if proposal["base_tree"] == proposal["result_tree"]:
            status = {"status": "no_changes", "proposal": proposal_ref, "verification": verification_ref}
            if resource_report is not None:
                os.replace(staged_summary, resource_summary)
                status["resource_summary"] = ref(workspace, resource_summary)
            return status
        staged_patch = scratch / "migration.patch"
        staged_patch.write_bytes(workspace.git_bytes(
            "diff", "--patch", "--full-index", "--no-renames", "--no-color",
            "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
            proposal["base_tree"], proposal["result_tree"], "--", cwd=reconstructed,
        ))
        base = workspace.checkout(proposal["base_tree"], scratch / "patch-check")
        workspace.apply_patch(base, staged_patch)
        if workspace.index_tree(base) != proposal["result_tree"]:
            raise WorkspaceError("Final patch did not reproduce the full verified production tree")
        verify_ref(workspace, proposal_ref)
        verify_ref(workspace, verification_ref)
        check_checkout(workspace, proposal)
        if resource_report is not None:
            os.replace(staged_summary, resource_summary)
        os.replace(staged_patch, target)
    return {
        "status": "published",
        **({"resource_summary": ref(workspace, resource_summary)} if resource_report is not None else {}),
        "patch": ref(workspace, target),
        "proposal": proposal_ref,
        "verification": verification_ref,
        "result_tree": proposal["result_tree"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_command = commands.add_parser("prepare", help="Reconstruct the exact production tree for phase 5")
    prepare_command.add_argument("--selection", required=True)
    prepare_command.add_argument("--output", required=True)
    publish_command = commands.add_parser("publish", help="Publish only the verified phase 5 tree")
    publish_command.add_argument("--proposal", required=True)
    publish_command.add_argument("--verification", required=True)
    args = parser.parse_args(argv)
    args.require_resources = True
    try:
        workspace = Workspace(args.work_dir, args.repo)
        result = (prepare if args.command == "prepare" else publish)(workspace, args)
    except (WorkspaceError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
