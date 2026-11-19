#!/usr/bin/env python3
"""Select an installed project Go without switching toolchains or downloading anything."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:(beta|rc)(\d+))?")
OFFLINE = {"GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off", "GOWORK": "off",
           "GOENV": "off", "GOFLAGS": "", "GOTELEMETRY": "off"}


def version_key(value):
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError(f"Unsupported Go version: {value}")
    major, minor, patch, stage, number = match.groups()
    # Starting with 1.21 the language version sorts before the first release including its RCs.
    language_only = patch is None and stage is None and (int(major), int(minor)) >= (1, 21)
    return (int(major), int(minor), -1 if language_only else int(patch or 0),
            {"beta": 0, "rc": 1, None: 2}[stage], int(number or 0))


def active_workspace(root, override=None):
    setting = os.environ.get("GOWORK", "") if override is None else override
    if setting == "off":
        return None
    if setting not in ("", "auto"):
        path = Path(setting)
        if override is None and not path.is_absolute():
            raise ValueError("GOWORK must name an absolute path")
        return path.resolve(strict=True)
    for directory in (root, *root.parents):
        work = directory / "go.work"
        if work.is_file():
            return work
    return None


def declarations(path):
    """Read enough top-level metadata to rank SDKs even when Go is absent."""
    result = {}
    uses = []
    if path is None:
        return result, uses
    block = None
    for line in path.read_text(encoding="utf-8").splitlines():
        # Keep quoted use paths with spaces and trailing // annotations apart.
        fields = re.findall(r'"(?:[^"\\]|\\.)*"|`[^`]*`|//.*|[()]|(?:(?!//)[^\s()])+', line)
        fields = [word for word in fields if not word.startswith("//")]
        if not fields:
            continue
        if fields == [")"]:
            block = None
            continue
        if fields[-1] == "(" and len(fields) == 2:
            block = fields[0]
            continue
        name, values = (block, fields) if block else (fields[0], fields[1:])
        if name in ("go", "toolchain", "module", "use"):
            if len(values) != 1 or (name != "use" and name in result):
                raise ValueError(f"Invalid or duplicate {name} directive in {path}")
            word = values[0]
            value = ast.literal_eval(word) if word.startswith('"') else word.strip('`')
            if name == "use":
                uses.append(value)
            else:
                result[name] = value
    if "go" in result:
        version_key(result["go"])
    toolchain = result.get("toolchain", "default")
    if toolchain != "default" and not re.fullmatch(r"go(" + VERSION.pattern + r")(?:-[\w.-]+)?", toolchain):
        raise ValueError(f"Invalid toolchain directive in {path}: {toolchain}")
    return result, uses


def workspace_modules(module, workspace, paths):
    if not workspace:
        return [module] if module else []
    members = [(workspace.parent / path).resolve() / "go.mod" for path in paths]
    if not members or len(members) != len(set(members)):
        raise ValueError(f"Workspace {workspace} needs distinct use modules")
    if module and module not in members:
        raise ValueError(f"Module {module} is not listed in {workspace} use")
    for item in members:
        if not item.is_file():
            raise ValueError(f"Workspace member has no go.mod: {item}")
    return members


def check_module(path, name, go_version, workspace_version):
    if not name:
        raise ValueError(f"Missing module directive in {path}")
    if (workspace_version and go_version and version_key(go_version) >= version_key("1.21")
            and version_key(go_version) > version_key(workspace_version)):
        raise ValueError(f"Active workspace go {workspace_version} is below module go {go_version} in {path}")


def read_sdk_config(sdk, module, workspace):
    work = json.loads(query(sdk, "work", "edit", "-json", workspace)) if workspace else {}
    files = workspace_modules(module, workspace, [item["DiskPath"] for item in work.get("Use") or []])
    names = set()
    for path in files:
        data = json.loads(query(sdk, "mod", "edit", "-json", path))
        name = (data.get("Module") or {}).get("Path")
        check_module(path, name, data.get("Go"), (work.get("Go") or "1.18") if workspace else None)
        if name in names:
            raise ValueError(f"Workspace repeats module {name}")
        names.add(name)


def shared_sdks(project):
    """Look in named SDK containers next to the project, never inside its source tree."""
    roots = set(project.resolve().parents)
    if work := os.environ.get("WORK_DIR"):
        roots.update(Path(work).resolve().parents)
    return sorted({directory / name for directory in roots for name in ("toolchains", "sdk", "sdks")
                   if (directory / name).is_dir() and not (directory / name).resolve().is_relative_to(project)})


def installed(explicit, sdk_dirs):
    home = Path.home()
    candidates = list(explicit)
    if os.environ.get("PROJECT_GO"):
        candidates.append(Path(os.environ["PROJECT_GO"]))
    for directory in os.get_exec_path():
        folder = Path(directory)
        candidates.append(folder / "go")
        candidates.extend(sorted(folder.glob("go[0-9].*")))
    if os.environ.get("GOROOT"):
        candidates.append(Path(os.environ["GOROOT"]) / "bin/go")
    managers = [
        Path(os.getenv("ASDF_DATA_DIR", home / ".asdf")) / "installs/golang",
        Path(os.getenv("MISE_DATA_DIR", home / ".local/share/mise")) / "installs/go",
        Path(os.getenv("GOENV_ROOT", home / ".goenv")) / "versions",
        Path(os.getenv("GVM_ROOT", home / ".gvm")) / "gos",
    ]
    for directory in [*sdk_dirs, *managers, home / "sdk", home / ".local", Path("/usr/local"), Path("/opt"), Path("/usr/lib")]:
        candidates.append(directory / "bin/go")
        candidates.extend(sorted(directory.glob("*/bin/go")))
        if directory in managers or directory in sdk_dirs:
            candidates.extend(sorted(directory.glob("*/go/bin/go")))
    caches = [Path(os.getenv("GOMODCACHE", home / "go/pkg/mod"))]
    caches += [Path(p) / "pkg/mod" for p in os.environ.get("GOPATH", "").split(os.pathsep) if p]
    for cache in caches:
        candidates.extend(sorted(cache.glob("golang.org/toolchain@*/bin/go")))
    return list(dict.fromkeys(p.resolve() for p in candidates if p.is_file() and os.access(p, os.X_OK)))


def query(go, *args):
    env = {k: v for k, v in os.environ.items() if k != "GOROOT"}
    run = subprocess.run([str(go), *map(str, args)], cwd="/", env={**env, **OFFLINE}, capture_output=True,
                         text=True, errors="replace", timeout=15)
    if run.returncode:
        raise ValueError((run.stderr or run.stdout).strip() or f"exit {run.returncode}")
    return run.stdout.strip()


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def select(module, workspace, candidates):
    try:
        mod, _ = declarations(module)
        work, uses = declarations(workspace)
        members = workspace_modules(module, workspace, uses)
        names = set()
        workspace_version = work.get("go", "1.18") if workspace else None
        minimums = [workspace_version] if workspace_version else []
        member_declarations = {}
        for path in members:
            member = mod if path == module else declarations(path)[0]
            member_declarations[str(path)] = member
            check_module(path, member.get("module"), member.get("go"), workspace_version)
            if "go" in member:
                minimums.append(member["go"])
            if member["module"] in names:
                raise ValueError(f"Workspace repeats module {member['module']}")
            names.add(member["module"])
    except (ValueError, OSError, SyntaxError) as exc:
        return {"status": "check_configuration", "project_go": None, "reason": str(exc)}
    # A toolchain directive is a suggestion. Use it as a target only in the absence of a go directive.
    minimum = max(minimums, key=version_key, default=None)
    target = mod.get("go") or minimum
    if target is None:
        suggested = mod.get("toolchain", work.get("toolchain", "default"))
        if suggested != "default":
            match = re.fullmatch(r"go(" + VERSION.pattern + r")(?:-[\w.-]+)?", suggested)
            target = match[1]
    desired = version_key(target) if target else None
    build_min = version_key(minimum) if minimum else None
    series = bool(target and re.fullmatch(r"\d+\.\d+", target))
    rejected = []
    choices = []
    for i, path in enumerate(candidates):
        try:
            output = query(path, "version")
            observed = re.search(r"\bgo version go(" + VERSION.pattern + r")(?=[\s+-]|$)", output)
            if not observed:
                raise ValueError("unrecognised Go release: " + output)
            actual = version_key(observed[1])
            if ((desired and actual < desired) or (build_min and actual < build_min)
                    or (actual[3] != 2 and actual != desired)):
                raise ValueError("outside the requested Go version range: " + output)
            matches = desired and (actual[:2] == desired[:2] if series else actual == desired)
            if not desired:
                rank, reason = (0, (), i), "system"
            elif matches:
                rank, reason = (0, tuple(-n for n in actual), i), "module_version"
            else:
                rank, reason = (1, actual, i), "compatible_newer"
            choices.append((rank, path, output, reason))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            rejected.append({"path": str(path), "reason": str(exc)})
    result = {"go_mod": mod, "go_work": work, "workspace": str(workspace) if workspace else None,
              "modules": [str(path) for path in members], "member_declarations": member_declarations,
              "requested": target, "rejected": rejected}
    errors = []
    for _, path, output, reason in sorted(choices):
        try:
            # Resolve PATH shims to the tested SDK. The absolute path remains usable from other directories.
            sdk = (Path(query(path, "env", "GOROOT")) / "bin/go").resolve(strict=True)
            if sdk != path and query(sdk, "version") != output:
                raise ValueError("SDK and launcher report different Go versions")
            try:
                read_sdk_config(sdk, module, workspace)
            except ValueError as exc:
                # An old SDK may predate workspaces, the toolchain directive or patch-level go directives.
                message = str(exc)
                old_grammar = "invalid go version" in message and "must match format 1.23" in message
                if not old_grammar and not any(hint in message for hint in ("unknown directive: toolchain", "unknown command")):
                    errors.append(message)
                raise
            release = re.search(r"\bgo version (go" + VERSION.pattern + r")(?=[\s+-]|$)", output)[1]
            identity = {"binary_sha256": file_digest(sdk)}
            tool_dir = Path(query(sdk, "env", "GOTOOLDIR"))
            for tool, role in (("asm", "assembler"), ("compile", "compiler")):
                actual = query(sdk, "tool", tool, "-V=full")
                expected = rf"^{tool} version {re.escape(release)}(?=[\s+-]|$)"
                if not re.search(expected, actual):
                    raise ValueError(f"SDK tool version differs from {release}: {actual}")
                identity[role + "_version"] = actual
                binary = tool_dir / (tool + (".exe" if os.name == "nt" else ""))
                if tool_dir.is_absolute() and binary.is_file():
                    identity[role + "_sha256"] = file_digest(binary)
            return {**result, "status": "selected", "project_go": str(sdk), "version": output,
                    "identity": identity, "reason": reason}
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            rejected.append({"path": str(path), "reason": str(exc)})
    if errors:
        return {**result, "status": "check_configuration", "project_go": None, "reason": errors[0]}
    return {**result, "status": "download_required", "project_go": None}


def verify_lock(module, workspace, entry):
    """A persistent selection is an identity, not another SDK discovery hint."""
    path = entry.get("project_go")
    invalid = {"status": "lock_invalid", "lock_status": "invalid", "project_go": path,
               "reuse_prior_evidence": False}
    if not isinstance(path, str) or not Path(path).is_absolute() or not entry.get("version"):
        return {**invalid, "reason": "阶段 1 工具链记录缺少绝对路径或实测版本；先核实该工具链。"}
    observed = select(module, workspace, [Path(path)])
    if observed["status"] != "selected":
        details = observed.get("reason") or str(observed.get("rejected"))
        return {**invalid, "reason": f"原工具链已失效或无法读取项目配置：{details}"}
    keys = ("project_go", "version", "identity", "requested", "go_mod", "go_work", "workspace", "modules",
            "member_declarations")
    changed = [key for key in keys if key in entry and entry[key] != observed[key]]
    if changed:
        return {**invalid, "reason": "阶段 1 工具链身份或配置已改变：" + ", ".join(changed)}
    has_identity = "identity" in entry
    return {**observed, "reason": entry.get("reason", observed["reason"]),
            "lock_status": "verified" if has_identity else "legacy_revalidated", "reuse_prior_evidence": has_identity}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True, help="The module used by the build")
    parser.add_argument("--go-work", help="Override GOWORK and automatic workspace discovery with a file or off")
    parser.add_argument("--candidate", type=Path, action="append", default=[], help="Additional installed Go executable")
    parser.add_argument("--sdk-dir", type=Path, action="append", default=[], help="Additional SDK or SDK parent directory")
    parser.add_argument("--verify-lock", type=Path, help="Verify just this previously selected SDK without discovery")
    args = parser.parse_args()
    try:
        if not args.project_root.is_dir():
            raise ValueError(f"Project directory missing: {args.project_root}")
        root = args.project_root.resolve()
        workspace = active_workspace(root, args.go_work)
        if workspace and root == workspace.parent and not (root / "go.mod").is_file():
            module = None
        else:
            module = next((d / "go.mod" for d in (root, *root.parents) if (d / "go.mod").is_file()), None)
        if args.verify_lock:
            result = verify_lock(module, workspace, json.loads(args.verify_lock.read_text(encoding="utf-8")))
        else:
            result = select(module, workspace, installed(args.candidate, [*args.sdk_dir, *shared_sdks(root)]))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
