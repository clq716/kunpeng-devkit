"""Read Go's selected assembly inputs from a delivery tree or an actual release build."""

import os
from pathlib import Path
import shlex
import subprocess
import tempfile

from plan9_workspace import WorkspaceError


def tracked_config(ws, checkout, cwd, filename):
    path = (cwd / filename).resolve()
    try:
        relative = path.relative_to(checkout).as_posix()
    except ValueError as exc:
        raise WorkspaceError("Go verification config is outside the sealed checkout: " + filename) from exc
    if not path.is_file():
        raise WorkspaceError("Go verification config is missing: " + filename)
    ws.git("--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative, cwd=checkout)


def verify_go_flags(ws, checkout, cwd, flags):
    remaining = iter(flags)
    for flag in remaining:
        if not flag.startswith("-"):
            continue
        name, equals, value = flag.lstrip("-").partition("=")
        if name in ("C", "n", "o", "overlay", "asmdecl"):
            raise WorkspaceError("Verification controls this Go flag: " + flag)
        if name == "modfile":
            path = value if equals else next(remaining, "")
            tracked_config(ws, checkout, cwd, path)


def assembly_source(target):
    return bool(target and target.get("kind") != "data" and target["file"].endswith(".s"))


def go_assembly_files(go, checkout, directory, env, args, *, dependencies, timeout=None):
    # NUL delimiters keep spaces and embedded newlines in Go package/file paths intact.
    template = '{{range .SFiles}}{{printf "%s/%s%c" $.Dir . 0}}{{end}}'
    mode = ["-deps"] if dependencies else ["-find", "-e"]
    if not dependencies:
        # A directory containing only ignored Go sources is not a buildable package.
        template = "{{if not .Error}}" + template + "{{end}}"
    argv = [go, "list", *mode, "-f", template, *args]
    try:
        result = subprocess.run(argv, cwd=directory, env=env, capture_output=True, timeout=timeout,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"Cannot list ARM64 assembly inputs in {directory}: {exc}") from exc
    if result.returncode:
        raise WorkspaceError("Cannot list ARM64 assembly inputs: " + result.stderr.decode(errors="replace").strip())
    files = set()
    for item in result.stdout.split(b"\0"):
        # go list terminates the template output of each package with a newline.
        value = item.lstrip(b"\n")
        if value:
            path = Path(os.fsdecode(value))
            if path.is_relative_to(checkout):
                files.add(path.relative_to(checkout).as_posix())
    return files


def checkout_environment(env, workspace, checkout, directory):
    # A tracked go.work may be used; never discover one above the temporary checkout.
    ancestors = [p for p in (directory, *directory.parents) if p.is_relative_to(checkout)]
    work = next((p / "go.work" for p in ancestors if (p / "go.work").is_file()), None)
    configured = env.get("GOWORK")
    if configured and configured not in {"off", "auto"}:
        original = Path(configured).resolve()
        if not original.is_relative_to(workspace.repo):
            raise WorkspaceError("Use a go.work tracked in the delivery tree")
        work = checkout / original.relative_to(workspace.repo)
    env = {**env, "GOWORK": str(work) if work and configured != "off" else "off"}
    if env["GOWORK"] == "off" and not any((p / "go.mod").is_file() for p in ancestors):
        env.setdefault("GO111MODULE", "off")
    return env


def planned_assembly_selection(workspace, plan, tree, paths):
    selection = {"considered": sorted(paths), "selected": []}
    context = plan.get("build_context") or {}
    # Historical accounting without a locked target cannot establish positive ARM64 coverage.
    if not paths or not context.get("go") or "arm64" not in context.get("goarches", []):
        return selection
    selected = set()
    with tempfile.TemporaryDirectory(dir=workspace.root, prefix="arm64-files-") as temporary:
        checkout = workspace.checkout(tree, Path(temporary) / "source")
        env = {**workspace.env, "GOENV": "off", **context.get("env", {}), "GOOS": context["goos"], "GOARCH": "arm64",
               "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off"}
        profiles = context.get("arm64_builds", {})
        if profiles:
            selection["by_build"] = {}
            for name, profile in profiles.items():
                directory = checkout / profile.get("cwd", ".")
                if not directory.is_relative_to(checkout) or directory.resolve() != directory:
                    raise WorkspaceError("Build directory is outside the delivery checkout")
                build_env = checkout_environment({**env, **profile.get("env", {})}, workspace, checkout, directory)
                verify_go_flags(workspace, checkout, directory, shlex.split(build_env.get("GOFLAGS", "")))
                verify_go_flags(workspace, checkout, directory, profile["args"])
                files = go_assembly_files(context["go"], checkout, directory, build_env, profile["args"],
                                          dependencies=True)
                selection["by_build"][name] = sorted(paths & files)
                selected.update(files)
        else:
            args = ["-tags=" + ",".join(context["tags"]), "."] if context["tags"] else ["."]
            for directory in sorted({(checkout / path).parent for path in paths}):
                if not directory.is_relative_to(checkout) or directory.resolve() != directory:
                    raise WorkspaceError("Assembly package is outside the delivery checkout")
                if directory.is_dir():
                    build_env = checkout_environment(env, workspace, checkout, directory)
                    verify_go_flags(workspace, checkout, directory, shlex.split(build_env.get("GOFLAGS", "")))
                    selected.update(go_assembly_files(context["go"], checkout, directory, build_env, args,
                                                     dependencies=False))
        if (workspace.git_bytes("diff", "--name-only", "-z", cwd=checkout)
                or workspace.git_bytes("ls-files", "--others", "-z", cwd=checkout)):
            raise WorkspaceError("Go assembly file selection changed the prepared source")
    selection["selected"] = sorted(paths & selected)
    return selection
