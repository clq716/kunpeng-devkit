"""Build the pinned CFG analyzer independently of the migration project.

Offline mode: the bundled ``vendor/`` tree supplies gasm-sdk (no module proxy
needed) and ``--build-go`` can point at a pre-downloaded go1.27.3 toolchain
(see references/offline-dependencies.md), making the build fully offline.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time


GO_VERSION = "go1.27.3"
# Generous enough for the first-time toolchain module download (~250MB via a
# mirror proxy); the cache persists in $WORK_DIR/build/plan9-cfg/cache/modules,
# so subsequent runs on the same WORK_DIR skip the download.
BUILD_TIMEOUT = 900
MODULE_FILES = ("go.mod", "go.sum", "main.go", "syntax.go", "hosts.go")


class PreparationError(ValueError):
    pass


def overlaps(first, second):
    return first == second or first in second.parents or second in first.parents


def output_directory(parent, name):
    directory = parent / name
    if directory.is_symlink():
        raise PreparationError(f"Output directory must not be a symlink: {directory}")
    directory.mkdir(exist_ok=True)
    return directory


def build_environment(project, build_dir, temporary, goproxy="off", gosumdb="off"):
    # Go may write to both module and build caches even when using -mod=readonly.
    cache = output_directory(build_dir, "cache")
    gopath = output_directory(cache, "gopath")
    module_cache = output_directory(cache, "modules")
    build_cache = output_directory(cache, "build")
    if goproxy == "off" and gosumdb != "off":
        raise PreparationError("Set an authorized GOPROXY before enabling an online checksum database")
    # Disallow launchers and version-specific Go binaries from the target source tree.
    path_entries = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        directory = Path(entry)
        if directory.is_absolute() and not overlaps(directory.resolve(), project):
            path_entries.append(entry)
    sandbox_tmp = output_directory(temporary, "tmp")
    sandbox_config = output_directory(temporary, "config")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GO")}
    environment.update(
        PATH=os.pathsep.join(path_entries),
        TMPDIR=str(sandbox_tmp),
        XDG_CONFIG_HOME=str(sandbox_config),
        LC_ALL="C",
        CGO_ENABLED="0",
        GOENV="off",
        GOFLAGS="",
        GOWORK="off",
        GOTMPDIR=str(sandbox_tmp),
        GOTOOLCHAIN=GO_VERSION,
        GOPATH=str(gopath),
        GOMODCACHE=str(module_cache),
        GOCACHE=str(build_cache),
        GOPROXY=goproxy,
        GOSUMDB=gosumdb,
        GOVCS="*:off",
        GOAUTH="off",
    )
    return environment


def run_go(executable, args, cwd, environment, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PreparationError(f"CFG helper preparation exceeded {BUILD_TIMEOUT} seconds")
    with subprocess.Popen(
        [str(executable), *args], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        text=True, encoding="utf-8", errors="replace",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise PreparationError(
                f"CFG helper preparation exceeded {BUILD_TIMEOUT} seconds during go {args[0]}"
            ) from error
    if process.returncode != 0:
        details = (stderr.strip() or stdout.strip())[-1400:]
        reason = f"go {args[0]} failed (exit {process.returncode})"
        raise PreparationError(f"{reason}: {details}" if details else reason)
    return stdout


def version_key(version_string):
    # "go1.26.10" -> (1, 26, 10); tolerate suffixes like "go1.27rc1" by best effort.
    digits = re.findall(r"\d+", version_string)
    return tuple(int(part) for part in digits[:3]) if len(digits) >= 3 else (0, 0, 0)


def prepare(project_root, work_dir, build_go, goproxy="off", gosumdb=""):
    if not project_root.is_absolute() or not work_dir.is_absolute():
        raise PreparationError("--project-root and --work-dir must be absolute paths")
    if work_dir.is_symlink():
        raise PreparationError("--work-dir must not be a symlink")
    project = project_root.resolve(strict=True)
    work = work_dir.resolve()
    if not project.is_dir() or work.is_relative_to(project):
        raise PreparationError("The project must be a directory and the work directory must be outside it")
    if overlaps(project, work / "build" / "plan9-cfg"):
        raise PreparationError("The CFG helper output directory must be disjoint from the project")

    work.mkdir(parents=True, exist_ok=True)
    build_dir = output_directory(output_directory(work, "build"), "plan9-cfg")
    destination = build_dir / "plan9-cfg"
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise PreparationError(f"Expected a regular CFG helper output: {destination}")

    source = Path(__file__).resolve().parent
    deadline = time.monotonic() + BUILD_TIMEOUT
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=build_dir) as temporary_path:
        temporary = Path(temporary_path)
        environment = build_environment(project, build_dir, temporary, goproxy, gosumdb)
        launcher = shutil.which(build_go or "go", path=environment["PATH"])
        if launcher is None:
            raise PreparationError("Go launcher unavailable; provide --build-go")
        launcher = Path(launcher).resolve(strict=True)
        if project == launcher or project in launcher.parents:
            raise PreparationError("The Go launcher must be outside the migration project")

        # Fail fast with actionable guidance when the launcher is older than the
        # pinned toolchain: Go refuses toolchain downloads under GOSUMDB=off
        # ("verifying module: checksum database disabled") and under GOPROXY=off.
        launcher_environment = dict(environment)
        launcher_environment["GOTOOLCHAIN"] = "local"
        launcher_version = version_key(run_go(
            launcher, ["version"], temporary, launcher_environment, deadline,
        ).strip())
        if launcher_version < version_key(GO_VERSION):
            if gosumdb == "off":
                raise PreparationError(
                    f"Go launcher {launcher} is {GO_VERSION}-incompatible and --gosumdb=off blocks the "
                    "toolchain download (Go requires checksum verification for toolchains). "
                    "Either drop --gosumdb=off (checksum database is served through GOPROXY mirrors), "
                    "or pre-download the go1.27.3 toolchain tarball and pass --build-go "
                    "(see references/offline-dependencies.md)"
                )
            if goproxy == "off":
                raise PreparationError(
                    f"Go launcher {launcher} is older than {GO_VERSION} and --goproxy=off blocks the "
                    "toolchain download. Either pass an authorized --goproxy, "
                    "or pre-download the go1.27.3 toolchain tarball and pass --build-go "
                    "(see references/offline-dependencies.md)"
                )

        for name in MODULE_FILES:
            shutil.copyfile(source / name, temporary / name)
        # Bundled vendor tree (gasm-sdk) removes the module-proxy dependency;
        # go build -mod=vendor reads it directly without touching GOMODCACHE.
        vendored = False
        if (source / "vendor").is_dir():
            shutil.copytree(source / "vendor", temporary / "vendor")
            vendored = True
        # Both Go commands see only the copied helper module and the same host environment.
        go_info = json.loads(run_go(
            launcher, ["env", "-json", "GOVERSION", "GOOS", "GOARCH", "GOHOSTOS", "GOHOSTARCH"],
            temporary, environment, deadline,
        ))
        if go_info["GOVERSION"] != GO_VERSION:
            raise PreparationError(f"Expected {GO_VERSION}, found {go_info['GOVERSION']}")
        if (go_info["GOOS"], go_info["GOARCH"]) != (go_info["GOHOSTOS"], go_info["GOHOSTARCH"]):
            raise PreparationError("CFG helper must be built for the Go host platform")

        fresh_binary = temporary / "plan9-cfg"
        run_go(
            launcher,
            ["build", "-mod=vendor" if vendored else "-mod=readonly",
             "-trimpath", "-buildvcs=false", "-o", str(fresh_binary), "."],
            temporary, environment, deadline,
        )
        for name in ("go.mod", "go.sum"):
            if (source / name).read_bytes() != (temporary / name).read_bytes():
                raise PreparationError(f"Go changed the pinned CFG helper {name}")
        if fresh_binary.is_symlink() or not fresh_binary.is_file() or not os.access(fresh_binary, os.X_OK):
            raise PreparationError("Go produced no executable CFG helper")
        if destination.is_symlink():
            raise PreparationError(f"CFG helper output must not be a symlink: {destination}")
        os.replace(fresh_binary, destination)

    return {
        "status": "available", "binary": str(destination), "go_version": GO_VERSION,
        "host": f"{go_info['GOHOSTOS']}/{go_info['GOHOSTARCH']}",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--build-go", help="Go launcher path (default: go on PATH); pass the bin/go of a pre-downloaded go1.27.3 toolchain tarball for offline builds")
    parser.add_argument("--goproxy", default="https://goproxy.cn,https://goproxy.io", help="Helper-module GOPROXY (default: CN-reachable mirrors, goproxy.cn first — the io mirror has shown TLS timeouts on large files; pass off for strict offline with --build-go)")
    parser.add_argument("--gosumdb", default="", help="Helper-module GOSUMDB (default: checksum database enabled, served through GOPROXY — required for toolchain downloads; pass off only with --build-go on a fully offline host)")
    args = parser.parse_args()
    try:
        result = prepare(args.project_root, args.work_dir, args.build_go, args.goproxy, args.gosumdb)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(json.dumps({"status": "unavailable", "binary": None, "message": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
