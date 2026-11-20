#!/usr/bin/env python3
"""Scan a frozen Go migration input without opening Native-generated implementations."""

import argparse
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, write_json


ROUTES = {"plan9", "native", "cgo-gas", "go", "support", "unknown"}
ASSEMBLY_SUFFIXES = {".s", ".S", ".asm"}
EXCLUDED_ROUTES = {"native", "unknown"}
SOURCE_TYPES = {"go", "c", "c++", "asm"}
BUILD_SYSTEMS = {"bazel", "make", "other"}
REPORT_SUFFIXES = {".csv", ".htm", ".html"}


def route_artifact(root, reference):
    raw = PurePosixPath(reference["path"])
    path = (root / raw).resolve(strict=True)
    if raw.is_absolute() or ".." in raw.parts or not path.is_relative_to(root):
        raise WorkspaceError("Use a work-directory relative source route or scan artifact")
    if not path.is_file() or sha256_file(path) != reference["sha256"]:
        raise WorkspaceError(f"Source route or scan artifact digest mismatch: {raw}")
    return path


def source_path(value):
    path = PurePosixPath(value)
    if (path.is_absolute() or not path.parts or path.as_posix() != value or
            ".." in path.parts or ".git" in path.parts or "\0" in value):
        raise WorkspaceError(f"Expected a normalized source path: {value!r}")
    return value


def bind_native_method(route, method):
    """Add a generator to a classified path without replacing its original evidence."""
    if not isinstance(method, str) or not method.isprintable() or not method.strip():
        raise WorkspaceError(f"Invalid Native generation method: {route['path']}")
    if route.get("method", method) != method:
        raise WorkspaceError(f"Cannot change a confirmed Native generation method: {route['path']}")
    return {**route, "method": method}


def load_routes(root, reference):
    """Resolve stage 2 classifications and their explicit later amendments."""
    chain, seen = [], set()
    while reference is not None:
        path = route_artifact(root, reference)
        if path in seen:
            raise WorkspaceError("Cycle in the source route manifest")
        seen.add(path)
        document = read_json(path)
        if document.get("schema_version") != 1 or not isinstance(document.get("files"), list):
            raise WorkspaceError(f"Expected source route manifest schema_version=1: {path}")
        chain.append((reference, document["files"]))
        reference = document.get("previous")
    if not chain:
        raise WorkspaceError("Source route manifest is required")
    result = {}
    for _, files in reversed(chain):
        local = set()
        for item in files:
            name = source_path(item["path"])
            route = item["route"]
            evidence = item["evidence"]
            if (name in local or route not in ROUTES or
                    not isinstance(evidence, str) or not evidence.strip()):
                raise WorkspaceError(f"Duplicate or invalid source route: {name}")
            if name in result and result[name]["route"] == "native" and route != "native":
                raise WorkspaceError(f"Cannot reassign a confirmed Native implementation: {name}")
            if route == "native":
                previous = result.get(name, {})
                original = previous if previous.get("route") == "native" else item
                item = bind_native_method(original, item["method"]) if "method" in item else original
            local.add(name)
            result[name] = item
    return result, [reference for reference, _ in chain]


def source_kind(path, routes):
    if path in routes:
        return routes[path]["route"]
    suffix = PurePosixPath(path).suffix
    if suffix in ASSEMBLY_SUFFIXES:
        return "unknown"
    return "go" if suffix == ".go" else "support"


def tree_files(workspace, tree):
    result = {}
    for row in workspace.git_bytes("ls-tree", "-rz", workspace.tree(tree)).split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        result[source_path(os.fsdecode(name))] = {"mode": mode, "kind": kind, "oid": oid}
    return result


def select_files(workspace, tree, route_ref):
    routes, _ = load_routes(workspace.root, route_ref)
    included, excluded = {}, {}
    for name, metadata in tree_files(workspace, tree).items():
        kind = source_kind(name, routes)
        if kind in EXCLUDED_ROUTES:
            excluded[name] = kind
        elif metadata["kind"] != "blob":
            raise WorkspaceError(f"Materialize the scoped dependency in the work copy before scanning: {name}")
        else:
            included[name] = {**metadata, "route": kind}
    return included, excluded


def current_scan_tree(workspace, tree):
    if (workspace.index_tree(workspace.repo) != workspace.tree(tree) or
            workspace.git_bytes("diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", tree, "--") or
            workspace.git_bytes("ls-files", "--others", "--exclude-standard", "-z")):
        raise WorkspaceError("Stage the actual pre-scan dependency and source inputs in the isolated candidate tree")


def create_view(workspace, view, included):
    # Read only selected Git blobs. CWD, includes and build paths keep the layout
    # of the candidate tree, including relative workspace and vendor paths.
    view.mkdir()
    directories = {parent.as_posix() for name in included for parent in PurePosixPath(name).parents}
    symlinks = {}
    with tempfile.TemporaryFile(dir=view.parent) as requests:
        requests.write("".join(metadata["oid"] + "\n" for metadata in included.values()).encode("ascii"))
        requests.seek(0)
        with subprocess.Popen(["git", "-C", str(workspace.repo), "cat-file", "--batch"], env=workspace.env,
                              stdin=requests, stdout=subprocess.PIPE) as process:
            try:
                for name, metadata in included.items():
                    count = read_blob_size(process.stdout, metadata["oid"])
                    path = view / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    mode = metadata["mode"]
                    if mode == "120000":
                        target = os.fsdecode(process.stdout.read(count))
                        normalized = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                        if (target.startswith("/") or normalized == "." or
                                normalized not in included and normalized not in directories):
                            raise WorkspaceError(f"Scan input symlink escapes or targets excluded content: {name}")
                        symlinks[name] = target
                    else:
                        with path.open("wb") as stream:
                            while count:
                                data = process.stdout.read(min(count, 1024 * 1024))
                                if not data:
                                    raise WorkspaceError(f"Incomplete scan input object for: {name}")
                                stream.write(data)
                                count -= len(data)
                        path.chmod(0o755 if mode == "100755" else 0o644)
                    if process.stdout.read(1) != b"\n":
                        raise WorkspaceError(f"Incomplete scan input object for: {name}")
                if process.stdout.read(1) or process.wait():
                    raise WorkspaceError("Failed to export the selected scan input objects")
            except BaseException:
                process.kill()
                raise
    for name, target in symlinks.items():
        (view / name).symlink_to(target)
    for name in symlinks:
        try:
            if not (view / name).resolve(strict=True).is_relative_to(view):
                raise WorkspaceError(f"Scan input symlink escapes the filtered view: {name}")
        except (OSError, RuntimeError) as error:
            raise WorkspaceError(f"Scan input symlink has no eligible target: {name}") from error


def read_blob_size(stream, oid):
    fields = stream.readline().decode("ascii").split()
    if len(fields) != 3 or fields[:2] != [oid, "blob"] or not fields[2].isdigit():
        raise WorkspaceError(f"Could not read the selected scan input object: {oid}")
    return int(fields[2])


def scan_parameters(source_types, build_system):
    types = source_types.split(",")
    if not types or set(types) - SOURCE_TYPES or len(types) != len(set(types)) or build_system not in BUILD_SYSTEMS:
        raise WorkspaceError("Invalid DevKit source types or build system")
    return ["-s", source_types, "-b", build_system, "-r", "all"]


def validate_scan(workspace, reference, base, *, current=False):
    path = route_artifact(workspace.root, reference)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep scan evidence outside the candidate repository")
    scan = read_json(path)
    if (scan.get("schema_version") != 2 or scan.get("base_commit") != base or
            type(scan.get("exit_code")) is not int or scan["exit_code"] != 0):
        raise WorkspaceError("Stage 4 needs successful routed DevKit evidence for the migration base")
    tree = scan["source_tree"]
    inputs, exclusions = select_files(workspace, tree, scan["source_routes"])
    if scan["files"] != inputs or scan["excluded"] != exclusions:
        raise WorkspaceError("DevKit evidence does not match the recorded source tree and routes")
    if current:
        current_scan_tree(workspace, tree)
    tool = scan["tool"]
    if (not Path(tool["path"]).is_absolute() or len(tool["sha256"]) != 64 or
            set(tool["sha256"]) - set("0123456789abcdef") or
            not tool["version"].strip()):
        raise WorkspaceError("DevKit evidence is missing its tool identity")
    parameters = scan_parameters(scan["source_types"], scan["build_system"])
    scan_root = PurePosixPath(scan["scan_root"])
    if not scan_root.is_absolute() or ".." in scan_root.parts:
        raise WorkspaceError("DevKit evidence is missing its original work directory")
    view_path, output_path = source_path(scan["view"]), source_path(scan["output"])
    expected = [tool["path"], "porting", "src-mig", "-i", str(scan_root / view_path),
                *parameters, "-o", str(scan_root / output_path)]
    if scan["argv"] != expected:
        raise WorkspaceError("DevKit evidence does not match its actual scanner arguments")
    view, output = workspace.path(view_path), workspace.path(output_path)
    if view.parent != output.parent or view.name != "source" or output.name != "reports":
        raise WorkspaceError("DevKit scan view and report directory do not match their isolated run")
    reports = scan["reports"]
    if not isinstance(reports, list) or not reports:
        raise WorkspaceError("DevKit evidence has no report")
    if len({item["path"] for item in reports}) != len(reports):
        raise WorkspaceError("Duplicate scan reports in DevKit evidence")
    for artifact in [scan["log"], *reports]:
        evidence = route_artifact(workspace.root, artifact)
        if evidence.is_relative_to(workspace.repo) or not evidence.stat().st_size:
            raise WorkspaceError(f"DevKit evidence is empty or inside the candidate repository: {evidence}")
    if (workspace.path(scan["log"]["path"]) != output.parent / "scan.log" or any(
            Path(report["path"]).suffix.lower() not in REPORT_SUFFIXES
            or not workspace.path(report["path"]).is_relative_to(output) for report in reports)):
        raise WorkspaceError("DevKit report and log must be distinct scanner artifacts")
    if "reused_from" in scan:
        original_ref = scan["reused_from"]
        original = read_json(route_artifact(workspace.root, original_ref))
        fields = ("files", "tool", "source_types", "build_system", "scan_root", "view", "output", "argv",
                  "exit_code", "log", "reports")
        if "reused_from" in original or any(original.get(field) != scan[field] for field in fields):
            raise WorkspaceError("Reused DevKit report has different inputs or evidence")
        validate_scan(workspace, original_ref, base)
    return scan


def run_scan(workspace, args):
    base = workspace.commit(args.base_commit)
    tree = workspace.tree(args.tree)
    current_scan_tree(workspace, tree)
    route_ref = ref(workspace, args.routes)
    inputs, excluded = select_files(workspace, tree, route_ref)
    parameters = scan_parameters(args.source_types, args.build_system)
    output = workspace.fresh_path(args.output)
    if output.is_relative_to(workspace.repo):
        raise WorkspaceError("Store the DevKit view and evidence outside the candidate repository")
    launcher = shutil.which(args.devkit)
    if not launcher:
        raise WorkspaceError("DevKit executable is unavailable")
    executable = Path(launcher).resolve(strict=True)
    if executable.is_relative_to(workspace.repo):
        raise WorkspaceError("Run DevKit from outside the candidate source tree")
    digest = sha256_file(executable)
    output.mkdir(parents=True)
    temp = output / "tmp"
    temp.mkdir()
    env = {**workspace.env, "TMPDIR": str(temp)}
    version = subprocess.run([str(executable), "--version"], cwd=output, env=env, check=False, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace")
    if version.returncode or not version.stdout.strip():
        raise WorkspaceError("DevKit --version did not identify a working scanner")
    tool = {"path": str(executable), "sha256": digest, "version": version.stdout.strip()}
    scan = {"schema_version": 2, "base_commit": base, "source_tree": tree, "source_routes": route_ref,
            "files": inputs, "excluded": excluded, "tool": tool,
            "source_types": args.source_types, "build_system": args.build_system}
    previous = None
    if args.reuse:
        previous_ref = ref(workspace, args.reuse)
        previous = validate_scan(workspace, previous_ref, base)
    if previous and all(previous[field] == scan[field] for field in ("files", "tool", "source_types", "build_system")):
        for field in ("scan_root", "view", "output", "argv", "exit_code", "log", "reports"):
            scan[field] = previous[field]
        scan["reused_from"] = previous.get("reused_from", previous_ref)
    else:
        view, reports = output / "source", output / "reports"
        create_view(workspace, view, inputs)
        reports.mkdir()
        command = [str(executable), "porting", "src-mig", "-i", str(view), *parameters, "-o", str(reports)]
        log = output / "scan.log"
        with log.open("wb") as stream:
            stream.write(("Command: " + repr(command) + "\n").encode())
            stream.flush()
            result = subprocess.run(command, cwd=view, env=env, stdin=subprocess.DEVNULL,
                                    stdout=stream, stderr=subprocess.STDOUT, check=False)
            stream.write(f"\nDevKit exit: {result.returncode}\n".encode())
        scan.update(scan_root=str(workspace.root), view=workspace.relative(view), output=workspace.relative(reports),
                    argv=command, exit_code=result.returncode,
                    log=ref(workspace, log),
                    reports=[ref(workspace, path) for path in sorted(reports.rglob("*"))
                             if path.is_file() and not path.is_symlink() and path.suffix.lower() in REPORT_SUFFIXES])
    if sha256_file(executable) != digest:
        raise WorkspaceError("DevKit executable changed during the scan")
    current_scan_tree(workspace, tree)
    evidence = output / "scan.json"
    write_json(evidence, scan)
    scan_ref = ref(workspace, evidence)
    validate_scan(workspace, scan_ref, base)
    # Stage 3 changes can be staged without a commit. Keep their exact scan tree replayable.
    workspace.git("update-ref", f"refs/plan9/scans/{tree}", tree)
    return scan_ref, scan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base-commit", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--routes", type=Path, required=True)
    parser.add_argument("--devkit", required=True)
    parser.add_argument("--source-types", default="go")
    parser.add_argument("--build-system", default="other", choices=sorted(BUILD_SYSTEMS))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reuse", type=Path)
    args = parser.parse_args()
    try:
        receipt, scan = run_scan(Workspace(args.work_dir, args.repo), args)
        print(json.dumps({"scan": receipt, "source_tree": scan["source_tree"], "reports": scan["reports"]},
                         ensure_ascii=False))
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
