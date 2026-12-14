"""Build the pinned CFG analyzer independently of the migration project.

Offline mode: the bundled ``vendor/`` tree supplies gasm-sdk (no module proxy
needed) and ``--build-go`` can point at a pre-downloaded Go >= 1.23 toolchain
(see environment-prepare/references/offline-dependencies.md), making the build fully offline.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time


MIN_GO_VERSION = "go1.23.0"
GO_VERSION = "go1.23"
# Generous enough for first-time fallback builds; with bundled vendor/ and a host
# Go >= 1.22, prepare completes fully offline in a few seconds.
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
        GOTOOLCHAIN="local",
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


def resolve_launcher(build_go, work_dir, sanitized_path):
    """Pick the Go launcher: `--build-go`, then registry / preflight.json, then the sanitized PATH.

    阶段 1 installs Go >= 1.23 under /opt/kunpeng-migration/tools and registers it as `go_cpg`. Taking
    only the PATH `go` made 阶段 4 fail on hosts whose PATH Go is older than the pinned toolchain.
    Returns `(launcher_path, source)`.
    """
    scripts_dir = Path(__file__).resolve().parent.parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    try:
        from go_toolchain import GoToolchainError, resolve_go
    except ImportError:
        resolve_go = None
        GoToolchainError = None

    if resolve_go is not None:
        try:
            resolved = resolve_go(
                explicit=build_go,
                min_version=MIN_GO_VERSION,
                work_dir=work_dir,
                path=sanitized_path,
            )
        except GoToolchainError as exc:
            raise PreparationError(str(exc)) from exc
        return Path(resolved["path"]).resolve(strict=True), resolved["source"]

    launcher = shutil.which(build_go or "go", path=sanitized_path)
    if launcher is None:
        raise PreparationError("Go launcher unavailable; provide --build-go")
    return Path(launcher).resolve(strict=True), "PATH"


def prepare(project_root, work_dir, build_go, goproxy="off", gosumdb="off", force=False):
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
    if not force and destination.is_file() and os.access(destination, os.X_OK):
        src_mtime = max((source / f).stat().st_mtime for f in MODULE_FILES if (source / f).exists())
        if destination.stat().st_mtime >= src_mtime:
            return {
                "status": "available",
                "binary": str(destination),
                "cached": True,
            }
    deadline = time.monotonic() + BUILD_TIMEOUT
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=build_dir) as temporary_path:
        temporary = Path(temporary_path)
        environment = build_environment(project, build_dir, temporary, goproxy, gosumdb)
        launcher, launcher_source = resolve_launcher(build_go, work, environment["PATH"])
        if project == launcher or project in launcher.parents:
            raise PreparationError("The Go launcher must be outside the migration project")

        # Fail fast with actionable guidance when the launcher is older than the
        # pinned toolchain: Go refuses toolchain downloads under GOSUMDB=off
        # ("verifying module: checksum database disabled") and under GOPROXY=off.
        launcher_environment = dict(environment)
        launcher_environment["GOTOOLCHAIN"] = "local"
        launcher_version_str = run_go(
            launcher, ["version"], temporary, launcher_environment, deadline,
        ).strip()
        launcher_version = version_key(launcher_version_str)
        if launcher_version < version_key(MIN_GO_VERSION):
            raise PreparationError(
                f"Go launcher {launcher} ({launcher_version_str}) is older than {MIN_GO_VERSION}; "
                "pass --build-go pointing at any installed Go >= 1.23 binary"
            )

        for name in MODULE_FILES:
            shutil.copyfile(source / name, temporary / name)
        vendored = False
        if (source / "vendor").is_dir():
            shutil.copytree(source / "vendor", temporary / "vendor")
            vendored = True
        go_info = json.loads(run_go(
            launcher, ["env", "-json", "GOVERSION", "GOOS", "GOARCH", "GOHOSTOS", "GOHOSTARCH"],
            temporary, environment, deadline,
        ))
        if version_key(go_info["GOVERSION"]) < version_key(MIN_GO_VERSION):
            raise PreparationError(f"Expected Go >= {MIN_GO_VERSION}, found {go_info['GOVERSION']}")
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
        "status": "available", "binary": str(destination), "go_version": go_info["GOVERSION"],
        "go_launcher": str(launcher), "go_source": launcher_source,
        "host": f"{go_info['GOHOSTOS']}/{go_info['GOHOSTARCH']}",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--build-go", help="Go launcher path (default: go on PATH); pass the bin/go of a pre-downloaded Go >= 1.23 toolchain tarball for offline builds")
    parser.add_argument("--goproxy", default="https://goproxy.cn,https://goproxy.io", help="Helper-module GOPROXY (default: CN-reachable mirrors, goproxy.cn first; the io mirror has shown TLS timeouts on large files; pass off for strict offline with --build-go)")
    parser.add_argument("--gosumdb", default="", help="Helper-module GOSUMDB (default: checksum database enabled, served through GOPROXY; required for toolchain downloads; pass off only with --build-go on a fully offline host)")
    parser.add_argument("--force", action="store_true", help="Rebuild plan9-cfg even if a cached up-to-date binary exists")
    args = parser.parse_args()
    try:
        result = prepare(args.project_root, args.work_dir, args.build_go, args.goproxy, args.gosumdb, force=args.force)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(json.dumps({"status": "unavailable", "binary": None, "message": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
