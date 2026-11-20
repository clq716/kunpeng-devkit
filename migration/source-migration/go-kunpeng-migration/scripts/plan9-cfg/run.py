#!/usr/bin/env python3
"""Extract Stage 2 assembly CFGs from an explicit list of source files."""

import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from uuid import uuid4

sys.dont_write_bytecode = True

from render import items, render, unresolved

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plan9_scan import load_routes, source_kind
from plan9_workspace import sha256_file


OUTPUT_DIRECTORY = "asm_graph"
ARTIFACTS = ("cfg.json", "cfg.md")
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


def check_destinations(directory_fd):
    for name in ARTIFACTS:
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(current.st_mode):
            raise ValueError(f"refusing to replace a symlink or non-file output: {name}")


def publish(work, data):
    reject_symlinks(work)
    work.mkdir(parents=True, exist_ok=True)
    work_fd = os.open(work, OPEN_DIRECTORY)
    try:
        try:
            os.mkdir(OUTPUT_DIRECTORY, dir_fd=work_fd)
        except FileExistsError:
            pass
        directory_fd = os.open(OUTPUT_DIRECTORY, OPEN_DIRECTORY, dir_fd=work_fd)
    finally:
        os.close(work_fd)

    staged = {}
    try:
        # Serialize the two replacements without locking unrelated graph artifacts.
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        check_destinations(directory_fd)
        for name, content in zip(ARTIFACTS, data):
            temporary = f".{name}.{uuid4().hex}"
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=directory_fd,
            )
            staged[name] = temporary
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
        for name, temporary in staged.items():
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            for temporary in staged.values():
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory_fd)


def run(args):
    project = absolute_directory(args.project_root, "--project-root", must_exist=True)
    work = absolute_directory(args.work_dir, "--work-dir", must_exist=False)
    if work.is_relative_to(project) or project.is_relative_to(work):
        raise ValueError("project and work directories must be disjoint")
    destination = work / OUTPUT_DIRECTORY
    for path in (destination, *(destination / name for name in ARTIFACTS)):
        reject_symlinks(path)

    selected = selected_files(project, args)
    if not selected:
        return {"status": "not_applicable", "reason": "no_files_selected", "selected_files": 0}

    if args.routes is not None:
        path = work / args.routes
        reject_symlinks(path)
        if ".." in path.parts or not path.is_relative_to(work):
            raise ValueError("source route manifest must stay within the work directory")
        routes, _ = load_routes(work, {"path": path.relative_to(work).as_posix(), "sha256": sha256_file(path)})
        for _, name in selected:
            if not Path(name).is_absolute() and source_kind(name, routes) != "plan9":
                raise ValueError(f"selected input is outside the ordinary Plan 9 source route: {name}")

    if ".." in args.extractor.parts:
        raise ValueError(f"parent traversal in extractor path: {args.extractor}")
    extractor = args.extractor.absolute()
    reject_symlinks(extractor)
    if extractor.is_relative_to(project) or not extractor.is_file() or not os.access(extractor, os.X_OK):
        raise ValueError("extractor must be an existing executable outside the project")
    checksums = digest_inputs(selected)
    command = [str(extractor), "-root", str(project)]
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
    if digest_inputs(selected) != checksums:
        raise ValueError("a selected source changed during extraction; neither output was published")
    publish(work, [process.stdout, markdown.encode("utf-8")])
    return {
        "status": graph["status"],
        "goarch": graph["goarch"],
        "selected_files": len(checksums),
        "hashed_files": len(graph["source_sha256"]),
        "functions": len(items(graph, "functions")),
        "diagnostics": len(items(graph, "diagnostics")),
        "unresolved_transfers": unresolved_count,
        "json": str(destination / "cfg.json"),
        "markdown": str(destination / "cfg.md"),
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
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
