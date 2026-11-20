#!/usr/bin/env python3
"""Seal and check stage-4 baseline evidence without running measurements."""

import argparse
import json
import re
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_scan import load_routes, validate_scan
from plan9_verify import arm64_binary, benchmark_samples
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def required_text(value, label):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise WorkspaceError("Missing or invalid " + label)
    return value


def required_object(value, label):
    if not isinstance(value, dict):
        raise WorkspaceError("Expected an object for " + label)
    return value


def command(value, label):
    if not isinstance(value, list) or not value or any(
            not isinstance(arg, str) or "\0" in arg for arg in value):
        raise WorkspaceError("Expected a recorded argument array for " + label)
    required_text(value[0], label + " executable")


def artifact(workspace, reference):
    reference = required_object(reference, "baseline artifact reference")
    required_text(reference.get("path"), "baseline artifact path")
    if not re.fullmatch(r"[a-f0-9]{64}", required_text(reference.get("sha256"), "baseline artifact SHA-256")):
        raise WorkspaceError("Invalid baseline artifact SHA-256")
    path = verify_ref(workspace, reference)
    if not path.is_file() or path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep baseline evidence outside the candidate repository")
    return path


def validate_measurement(workspace, row, scoped_workloads):
    host = required_object(row.get("host"), "baseline host")
    if host.get("system") != "Linux" or host.get("machine") not in ("arm64", "aarch64"):
        raise WorkspaceError("A measured baseline requires a native Linux/arm64 host")
    for field in ("node", "release"):
        required_text(host.get(field), "host " + field)

    go = required_object(row.get("go"), "baseline Go toolchain")
    version = required_text(go.get("version"), "Go version")
    digest = required_text(go.get("sha256"), "Go SHA-256")
    if (not Path(required_text(go.get("path"), "Go path")).is_absolute()
            or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise WorkspaceError("Go identity requires its actual absolute path and SHA-256")
    if "version_log" in go:
        versions = artifact(workspace, go["version_log"]).read_text(encoding="utf-8").splitlines()
        if version not in versions:
            raise WorkspaceError("Recorded Go version differs from its version log")

    if not arm64_binary(artifact(workspace, row.get("binary"))):
        raise WorkspaceError("Baseline test binary must be Linux/arm64 ELF")
    build = required_object(row.get("build"), "baseline build")
    command(build.get("argv"), "baseline build")
    artifact(workspace, build.get("log"))

    workloads = row.get("workloads")
    if not isinstance(workloads, list) or not workloads:
        raise WorkspaceError("A measured baseline needs at least one observed workload")
    workload_ids = set()
    for workload in workloads:
        workload = required_object(workload, "baseline workload")
        identifier = required_text(workload.get("id"), "workload ID")
        if identifier in workload_ids:
            raise WorkspaceError("Duplicate baseline workload: " + identifier)
        workload_ids.add(identifier)
        entry = required_text(workload.get("entry"), "benchmark entry")
        conditions = required_text(workload.get("conditions"), "measurement conditions")
        name = required_text(workload.get("benchmark"), "benchmark name")
        if not re.fullmatch(r"Benchmark\S+", name):
            raise WorkspaceError("Expected the complete Go benchmark name: " + name)
        subject = workload.get("input")
        artifact(workspace, subject)
        if scoped_workloads is not None:
            frozen = scoped_workloads.get(identifier)
            if (frozen is None or entry not in (frozen["entry"], frozen.get("default_entry"))
                    or conditions != frozen["conditions"] or subject["sha256"] != frozen["input_sha256"]
                    or ("benchmark" in frozen and name not in (frozen["benchmark"], frozen.get("default_benchmark")))):
                raise WorkspaceError("Baseline workload differs from the confirmed performance scope: " + identifier)
        command(workload.get("argv"), "baseline benchmark")
        samples = artifact(workspace, workload.get("samples"))
        try:
            durations = benchmark_samples(samples, name)
        except (KeyError, TypeError) as error:
            raise WorkspaceError("Malformed raw benchmark samples: " + name) from error
        if not all(value > 0 for value in durations):
            raise WorkspaceError("Baseline benchmark durations must be positive: " + name)
        profiles = workload.get("profiles", [])
        if not isinstance(profiles, list):
            raise WorkspaceError("Baseline profiles must be a list of artifact references")
        for profile in profiles:
            artifact(workspace, profile)


def validate_document(workspace, document, base, scan_ref, *, current, scope=None, derive_tree=False):
    base_tree = workspace.commit_tree(base)
    if (type(document.get("schema_version")) is not int or document["schema_version"] != 1
            or document.get("base_commit") != base or document.get("scan") != scan_ref):
        raise WorkspaceError("Baseline receipt must identify this migration base and DevKit scan")
    scan = validate_scan(workspace, scan_ref, base, current=current)
    scanned_tree = scan["source_tree"]
    if derive_tree and "scanned_tree" not in document:
        document = {**document, "scanned_tree": scanned_tree}
    if document.get("scanned_tree") != scanned_tree:
        raise WorkspaceError("Baseline receipt scanned tree differs from the DevKit scan")

    trees = {"original": base_tree, "candidate_start": scanned_tree}
    results = document.get("results")
    if not isinstance(results, list) or not results:
        raise WorkspaceError("Record the original baseline outcome")
    scoped_workloads = None if scope is None else {row["id"]: row for row in scope["workloads"]}
    roles = set()
    for row in results:
        row = required_object(row, "baseline result")
        role = row.get("role")
        if not isinstance(role, str) or role not in trees or role in roles:
            raise WorkspaceError("Record each original or candidate-start baseline role at most once")
        roles.add(role)
        measured_tree = trees[role]
        if "compatibility_scan" in row:
            if role != "candidate_start":
                raise WorkspaceError("Only a candidate-start baseline can use a compatibility scan")
            compatibility = validate_scan(workspace, row["compatibility_scan"], base)
            _, route_chain = load_routes(workspace.root, compatibility["source_routes"])
            if scan["source_routes"] not in route_chain:
                raise WorkspaceError("The compatibility scan must reuse or extend the task scan source routes")
            measured_tree = compatibility["source_tree"]
        if row.get("measured_tree") != measured_tree:
            raise WorkspaceError("Baseline measurement tree does not match its " + role + " role")
        if row.get("status") == "measured":
            validate_measurement(workspace, row, scoped_workloads)
        elif row.get("status") == "unavailable":
            required_text(row.get("reason"), "reason the baseline is unavailable")
            if any(key in row for key in ("host", "go", "binary", "build", "workloads")):
                raise WorkspaceError("An unavailable baseline cannot contain measurement results")
            if "evidence" in row:
                artifact(workspace, row["evidence"])
        else:
            raise WorkspaceError("Baseline status must be measured or unavailable")
    if "original" not in roles:
        raise WorkspaceError("Record the original baseline outcome even when only the scan tree can be measured")
    return document


def validate_baseline(workspace, reference, base, scan_ref, *, current=False, scope=None):
    """Validate an archived receipt against the exact scan reference of its task."""
    document = read_json(artifact(workspace, reference))
    return validate_document(workspace, document, base, scan_ref, current=current, scope=scope)


def record(workspace, spec, output):
    document = read_json(artifact(workspace, ref(workspace, spec)))
    receipt = validate_document(workspace, document, document["base_commit"], document["scan"],
                                current=True, derive_tree=True)
    path = workspace.fresh_path(output)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the baseline receipt outside the candidate repository")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, receipt)
    return ref(workspace, path), receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    checkout = commands.add_parser("checkout", help="Create an isolated measurement copy of the migration base commit")
    checkout.add_argument("--base", required=True)
    checkout.add_argument("--output", type=Path, required=True)
    author = commands.add_parser("record")
    author.add_argument("--spec", type=Path, required=True)
    author.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("check")
    check.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        workspace = Workspace(args.work_dir, args.repo)
        if args.command == "checkout":
            tree = workspace.commit_tree(args.base)
            destination = workspace.checkout(tree, args.output)
            print(json.dumps({"checkout": workspace.relative(destination), "tree": tree, "base_commit": args.base}))
            return
        if args.command == "record":
            reference, receipt = record(workspace, args.spec, args.output)
        else:
            reference = ref(workspace, args.receipt)
            document = read_json(artifact(workspace, reference))
            receipt = validate_baseline(workspace, reference, document["base_commit"], document["scan"])
        print(json.dumps({"baseline": reference, "scanned_tree": receipt["scanned_tree"]}, ensure_ascii=False))
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
