#!/usr/bin/env python3
"""Extract assembly control flow and a typed code property graph from selected Plan 9 sources."""

import argparse
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from uuid import uuid4

sys.dont_write_bytecode = True

from render import items, render, unresolved
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cpg import build_cpg


CFG_DIRECTORY = "asm_graph"
ARTIFACTS = {"cfg.json": CFG_DIRECTORY, "cfg.md": CFG_DIRECTORY, "cpg.json": "cpg"}
ARCHITECTURES = ("amd64", "arm64")
OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def reject_symlinks(path):
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError(f"symlink in path: {component}")


def absolute_directory(path, option, must_exist):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{option} requires a normalized absolute path")
    reject_symlinks(path)
    if (must_exist or path.exists()) and not path.is_dir():
        raise ValueError(f"{option} is not a directory: {path}")
    return path


def selected_files(project, args):
    selected = {}
    for arch in ARCHITECTURES:
        for supplied in getattr(args, arch):
            if ".." in supplied.parts:
                raise ValueError(f"parent traversal in selected {arch} input: {supplied}")
            path = supplied if supplied.is_absolute() else project / supplied
            reject_symlinks(path)
            if path.suffix != ".s" or not path.is_file():
                raise ValueError(f"selected {arch} input is not a regular .s file: {path}")
            # Project files stay relative in the graph. External inputs are only
            # possible as explicitly provided absolute dependency paths.
            name = str(path.relative_to(project)) if path.is_relative_to(project) else str(path)
            selected[(arch, name)] = path
    return selected


def digest_inputs(selected):
    checksums = {}
    for (_, name), path in sorted(selected.items()):
        if name in checksums:
            continue
        reject_symlinks(path)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"selected input stopped being a regular file: {path}")
            hasher = sha256()
            for piece in iter(lambda: source.read(1024 * 1024), b""):
                hasher.update(piece)
            checksums[name] = hasher.hexdigest()
    return checksums


def ordinary_routes(work, path):
    # Old stage manifests may contain amendments referenced by SHA-256.
    chain, seen = [], set()
    expected = None
    while True:
        reject_symlinks(path)
        if not path.is_relative_to(work) or ".." in path.parts or path in seen:
            raise ValueError(f"invalid or cyclic route manifest: {path}")
        seen.add(path)
        content = path.read_bytes()
        if expected is not None and sha256(content).hexdigest() != expected:
            raise ValueError(f"route manifest digest mismatch: {path}")
        data = json.loads(content)
        if data.get("schema_version") != 1 or not isinstance(data.get("files"), list):
            raise ValueError(f"invalid route manifest: {path}")
        chain.append(data["files"])
        parent = data.get("previous")
        if parent is None:
            break
        previous = Path(parent["path"])
        if previous.is_absolute():
            raise ValueError("expected a work-directory relative route manifest")
        path, expected = work / previous, parent["sha256"]
    routes = {}
    for files in reversed(chain):
        unique = set()
        for item in files:
            name, route = item["path"], item["route"]
            relative = Path(name)
            if (relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts
                    or relative.as_posix() != name or name in unique or not item["evidence"].strip()
                    or route not in {"plan9", "native", "cgo-gas", "go", "support", "unknown"}):
                raise ValueError(f"duplicate or invalid route: {name}")
            if routes.get(name) == "native" and route != "native":
                raise ValueError(f"confirmed Native route cannot be reassigned: {name}")
            unique.add(name)
            routes[name] = route
    return routes


def validate_result(graph, selected, checksums):
    status = graph.get("status")
    if status not in {"complete", "partial"}:
        raise ValueError("extractor output is missing a valid complete/partial status")
    archs = {arch for arch, _ in selected}
    if set((graph.get("goarch") or "").split(",")) != archs:
        raise ValueError("extractor output architectures differ from the selection")

    files = set(items(graph, "files"))
    digests = graph.get("source_sha256")
    if not isinstance(digests, dict) or not set(digests) <= files or files != set(checksums):
        raise ValueError("extractor output files or digest keys differ from its explicit selection")
    if any(checksums[name] != digest for name, digest in digests.items()):
        raise ValueError("extractor source digest does not match the selected bytes")

    diagnostics = items(graph, "diagnostics")
    diagnostic_files = {entry.get("file") for entry in diagnostics if entry.get("file")}
    if not diagnostic_files <= set(checksums):
        raise ValueError("extractor diagnostic refers to a file outside its selection")
    if not (set(checksums) - set(digests)) <= diagnostic_files:
        raise ValueError("extractor omitted a selected input without a diagnostic")
    unresolved_count = 0
    for function in items(graph, "functions"):
        filename = function.get("file")
        if (function.get("goarch"), filename) not in selected or filename not in digests:
            raise ValueError("extracted function could not be traced to a selected source and architecture")
        unresolved_count += sum(unresolved(edge) for edge in items(function, "edges"))
    if status == "complete" and (set(digests) != set(checksums) or diagnostics or unresolved_count):
        raise ValueError("complete output must account for all inputs and have no extraction gaps")
    if status == "partial" and not (diagnostics or unresolved_count):
        raise ValueError("partial extractor output must include a diagnostic or an unresolved transfer")
    return unresolved_count


def check_destinations(directories):
    for name, directory in ARTIFACTS.items():
        directory_fd = directories[directory]
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(current.st_mode):
            raise ValueError(f"refusing to replace a symlink or non-file output: {name}")


def _validate_tag(tag):
    if tag is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(tag)):
        raise ValueError(f"--tag contains invalid characters: {tag!r}")
    return str(tag)


def publish(work, data, tag=None):
    reject_symlinks(work)
    work.mkdir(parents=True, exist_ok=True)
    with ExitStack() as resources:
        work_fd = os.open(work, OPEN_DIRECTORY)
        resources.callback(os.close, work_fd)
        directories = {}
        for directory in dict.fromkeys(ARTIFACTS.values()):
            try:
                os.mkdir(directory, dir_fd=work_fd)
            except FileExistsError:
                pass
            directory_fd = os.open(directory, OPEN_DIRECTORY, dir_fd=work_fd)
            resources.callback(os.close, directory_fd)
            if tag:
                try:
                    os.mkdir(tag, dir_fd=directory_fd)
                except FileExistsError:
                    pass
                tag_fd = os.open(tag, OPEN_DIRECTORY, dir_fd=directory_fd)
                resources.callback(os.close, tag_fd)
                directories[directory] = tag_fd
            else:
                directories[directory] = directory_fd

        # Use the CFG directory lock for the whole graph artifact set.
        fcntl.flock(directories[CFG_DIRECTORY], fcntl.LOCK_EX)
        check_destinations(directories)
        staged = {}
        try:
            for name, content in data.items():
                directory_fd = directories[ARTIFACTS[name]]
                temporary = f".{name}.{uuid4().hex}"
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=directory_fd,
                )
                staged[name] = (directory_fd, temporary)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(content)
            for name, (directory_fd, temporary) in staged.items():
                os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        finally:
            for directory_fd, temporary in staged.values():
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass


def run(args):
    project = absolute_directory(args.project_root, "--project-root", must_exist=True)
    work = absolute_directory(args.work_dir, "--work-dir", must_exist=False)
    tag = _validate_tag(getattr(args, "tag", None))
    if work.is_relative_to(project):
        raise ValueError("work directory must be outside the project")
    for directory in set(ARTIFACTS.values()):
        output = work / directory
        if output.is_relative_to(project) or project.is_relative_to(output):
            raise ValueError(f"graph artifact directory must be disjoint from the project: {output}")
    destinations = {
        name: (work / directory / tag / name if tag else work / directory / name)
        for name, directory in ARTIFACTS.items()
    }
    for path in destinations.values():
        reject_symlinks(path)

    selected = selected_files(project, args)
    if not selected:
        return {"status": "not_applicable", "reason": "no_files_selected", "selected_files": 0}

    if args.routes is not None:
        path = work / args.routes
        reject_symlinks(path)
        if ".." in path.parts or not path.is_relative_to(work):
            raise ValueError("source route manifest must stay within the work directory")
        routes = ordinary_routes(work, path)
        for _, name in selected:
            if not Path(name).is_absolute() and routes.get(name) != "plan9":
                raise ValueError(f"selected input is outside the ordinary Plan 9 source route: {name}")

    if ".." in args.extractor.parts:
        raise ValueError(f"parent traversal in extractor path: {args.extractor}")
    extractor = args.extractor.absolute()
    reject_symlinks(extractor)
    if extractor.is_relative_to(project) or not extractor.is_file() or not os.access(extractor, os.X_OK):
        raise ValueError("extractor must be an existing executable outside the project")
    checksums = digest_inputs(selected)
    command = [str(extractor), "-root", str(project), "-tags", args.tags,
               "-amd64-level", str(args.amd64_level)]
    if args.go_version:
        command.extend(("-go-version", args.go_version))
    else:
        goversion = subprocess.run([args.project_go, "env", "GOVERSION"], cwd=project,
                                   check=True, capture_output=True, text=True).stdout.strip()
        command.extend(("-go-version", goversion))
    if args.cgo:
        command.append("-cgo")
    for option in ("module", "revision"):
        value = getattr(args, option)
        if value is not None:
            command.extend(("-" + option, value))
    for arch, name in sorted(selected):
        command.extend(("-" + arch, name))

    process = subprocess.run(command, capture_output=True, check=False)
    if process.returncode:
        detail = process.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"extractor exited with {process.returncode}" + (f": {detail}" if detail else ""))
    graph = json.loads(process.stdout)
    unresolved_count = validate_result(graph, selected, checksums)
    markdown = render(graph)
    cfg = {key: value for key, value in graph.items() if key != "go_host_facts"}
    cfg_bytes = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
    cpg = build_cpg(graph)
    cpg["source_root"] = str(project)
    host_paths = {("go", name):project / name for name in cpg["go_source_sha256"]}
    if digest_inputs(host_paths) != cpg["go_source_sha256"]:
        raise ValueError("a Go host source changed during extraction")
    if digest_inputs(selected) != checksums:
        raise ValueError("a selected source changed during extraction; graph artifacts were not published")
    publish(work, {
        "cfg.json": cfg_bytes,
        "cfg.md": markdown.encode("utf-8"),
        "cpg.json": json.dumps(cpg, ensure_ascii=False).encode("utf-8"),
    }, tag=tag)
    return {
        "status": graph["status"],
        "goarch": graph["goarch"],
        "selected_files": len(checksums),
        "hashed_files": len(graph["source_sha256"]),
        "functions": len(items(graph, "functions")),
        "diagnostics": len(items(graph, "diagnostics")),
        "unresolved_transfers": unresolved_count,
        "json": str(destinations["cfg.json"]),
        "markdown": str(destinations["cfg.md"]),
        "cpg": str(destinations["cpg.json"]),
        "cpg_status": cpg["cpg_status"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extractor", type=Path, required=True, help="prepared standalone extractor executable")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--routes", type=Path, help="source route manifest for project files")
    parser.add_argument("--module")
    parser.add_argument("--revision")
    parser.add_argument("--amd64", type=Path, action="append", default=[])
    parser.add_argument("--arm64", type=Path, action="append", default=[])
    parser.add_argument("--go-version", help="effective project Go version (default: project go env GOVERSION)")
    parser.add_argument("--project-go", default="go", help="project Go executable for version lookup")
    parser.add_argument("--tags", default="", help="effective project build tags, comma separated")
    parser.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="effective GOAMD64 level")
    parser.add_argument("--cgo", action="store_true", help="enable the project cgo build tag")
    parser.add_argument("--tag", help="Optional target slug to publish under cpg/<tag>/ and asm_graph/<tag>/ without contending on cpg.lock")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
