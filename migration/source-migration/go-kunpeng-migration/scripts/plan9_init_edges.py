"""Distinguish initialization writes from a later synchronous public call."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from plan9_assembly_files import checkout_environment
from plan9_workspace import WorkspaceError


def checked(args, cwd, env, data=None):
    try:
        run = subprocess.run(
            args, cwd=cwd, env=env, input=data, capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"Cannot inspect Go initialization evidence in {cwd}: {exc}") from exc
    if run.returncode:
        raise WorkspaceError(f"Go initialization inspection in {cwd}: {run.stderr.strip()}")
    return run.stdout


def package(root, directory, go, env, tags):
    cwd = root / directory
    if cwd.resolve() != cwd or not cwd.is_relative_to(root):
        raise WorkspaceError("Keep initialization evidence inside the source tree")
    args = [go, "list", "-e", "-find", "-json"]
    listing = json.loads(checked([*args, *(["-tags=" + ",".join(tags)] if tags else []), "."], cwd, env))
    if listing.get("Error"):
        message = listing["Error"].get("Err", "")
        if "build constraints exclude all Go files" not in message and "no Go files" not in message:
            raise WorkspaceError(f"Cannot resolve source initialization declarations in {directory}: {message}")
    files = [str(directory / n) for n in listing.get("GoFiles", []) + listing.get("CgoFiles", [])]
    if any(not (root / f).resolve().is_relative_to(root) for f in files):
        raise WorkspaceError("Selected initialization source lies outside the project tree")
    path = listing["ImportPath"]
    # Outside a module/GOPATH, go list includes the temporary checkout's path.
    return {
        "Path": str(directory) if path.startswith("_/") else path,
        "Files": sorted(files),
        "SFiles": {str(directory / n) for n in listing.get("SFiles", [])},
    }


def analyze(root, functions, context, rows=()):
    by_arch = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for f in functions:
        match = re.fullmatch(r"(?:·)?([^·.<> ()]+)(?:\(SB\))?", f["symbol"])
        if match and match[1].isidentifier():
            by_arch[f["goarch"]][Path(f["file"]).parent][match[1]].append(f)
    found, issues = {}, []
    for arch, directories in by_arch.items():
        selected = {}
        for directory, members in directories.items():
            # Cheap prefilter for Go calls. Only the Go AST can establish an edge.
            pattern = re.compile(rb"\b(?:" + b"|".join(re.escape(k.encode()) for k in members) + rb")\s*\(")
            for file in sorted((root / directory).glob("*.go")):
                if file.name.endswith("_test.go"):
                    continue
                value = file.read_bytes()
                if b"=" in value and pattern.search(value):
                    selected[directory] = members
                    break
        if not selected:
            continue
        go = context.get("go") or shutil.which("go")
        if not go:
            raise WorkspaceError("Go is needed to resolve the source initialization and public entry declarations")
        env = {k: v for k, v in os.environ.items() if k not in {"GOWORK", "GO111MODULE", "GOROOT", "GOEXPERIMENT"}}
        env.update(
            {
                "GOENV": "off",
                "GOFLAGS": "",
                **context.get("env", {}),
                "GOOS": context["goos"],
                "GOARCH": arch,
                "GOTOOLCHAIN": "local",
                "GOPROXY": "off",
                "GOSUMDB": "off",
            }
        )
        # Use module identities (also in nested modules) and ordinary GOPATH identities elsewhere.
        public = defaultdict(lambda: defaultdict(list))
        selected_ids = {
            f["id"] for members in selected.values() for overloads in members.values() for f in overloads
        }
        for row in rows:
            if selected_ids.intersection(row["functions"]) and "." not in row["symbol"]:
                public[Path(row["file"]).parent][row["file"]].append(row["symbol"])
        packages, by_pkg = [], {}
        for directory in sorted(selected.keys() | public.keys()):
            # A preconfigured GOWORK is not inherited; resolve only source-owned workspace files.
            pkg_env = checkout_environment(env, None, root, root / directory)
            pkg = package(root, directory, go, pkg_env, context.get("tags", []))
            selected_files = pkg.pop("SFiles")
            members = {}
            for symbol, candidates in selected.get(directory, {}).items():
                active = [f["id"] for f in candidates if f["file"] in selected_files]
                if len(active) == 1:
                    members[symbol] = active[0]
            packages.append({**pkg, "Producers": sorted(members), "Entries": public.get(directory, {})})
            by_pkg[pkg["Path"]] = members
        host = {k: v for k, v in os.environ.items() if k not in {"GOOS", "GOARCH", "GOEXPERIMENT", "GOROOT"}}
        host.update(
            GO111MODULE="off",
            GOENV="off",
            GOWORK="off",
            GOTOOLCHAIN="local",
            GOPROXY="off",
            CGO_ENABLED="0",
            GOFLAGS="",
        )
        helper = Path(__file__).with_name("plan9-init-edge") / "main.go"
        query = {"Root": str(root), "Packages": packages}
        result = json.loads(checked([go, "run", str(helper)], root, host, json.dumps(query)))
        for edge in result["Edges"] or []:
            source = by_pkg[edge["package"]][edge["producer"]]
            fn = root / edge["file"]
            edge["source_sha256"] = hashlib.sha256(fn.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            found.setdefault(source, []).append(edge)
            for reader in result["Readers"] or []:
                if (reader["qualifier"] or reader["package"], reader["cache"]) != (edge["package"], edge["cache"]):
                    continue
                for row in rows:
                    if source in row["functions"] and (row["file"], row["symbol"]) == (
                        reader["file"],
                        reader["symbol"],
                    ):
                        issues.append(
                            {
                                "function_id": source,
                                "entry": row["entry"],
                                "producer": edge,
                                "consumer": reader,
                                "next_action": "plan_initialization_and_public_cache_consumption",
                            }
                        )
    return found, issues


@lru_cache(maxsize=8)
def _inspect_frozen(ws, base, sources, context, entries, tool_identity):
    if not sources:
        return {}, []
    functions = [dict(zip(("id", "file", "goarch", "symbol"), source)) for source in sources]
    with tempfile.TemporaryDirectory(prefix="init-edges-", dir=ws.root) as directory:
        root = ws.checkout(ws.commit_tree(base), Path(directory) / "source")
        return analyze(root, functions, json.loads(context), json.loads(entries))


def verify_frozen(ws, base, functions, context, tasks, known, *, require_match=True):
    rows = [row for task in tasks.values() for row in task.get("business_entries", [])]
    sources = tuple((f["id"], f["file"], f["goarch"], f["symbol"]) for f in functions.values())
    go = context.get("go") or shutil.which("go")
    tool_identity = None
    if go and Path(go).is_file():
        stat = Path(go).stat()
        tool_identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    actual, issues = _inspect_frozen(
        ws, base, sources, json.dumps(context, sort_keys=True), json.dumps(rows, sort_keys=True), tool_identity
    )
    if require_match and actual != known:
        raise WorkspaceError(
            "Stage 2 initialization effects differ from the selected source build. "
            "Regenerate the handoff using the locked Go and source tags."
        )
    if not require_match and issues:
        producer = issues[0]["producer"]
        raise WorkspaceError(
            f"Refresh Stage 2 to capture {producer['file']}:{producer['line']}, "
            "where the assembly result is cached before its public consumer executes."
        )
    owners = {name: task["id"] for task in tasks.values() for name in task["functions"]}
    return [dict(task_id=owners[issue["function_id"]], **issue) for issue in issues]
