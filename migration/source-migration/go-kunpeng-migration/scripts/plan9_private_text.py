"""Prove an unexported assembly entry has no incoming references in a closed module build."""

import argparse
from collections import defaultdict
from functools import lru_cache
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from plan9_workspace import WorkspaceError, read_json, sha256_file, write_json

NONE = {"status": "unproven", "functions": {}}


def run(args, cwd, env, *, data=None):
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        input=data,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if result.returncode:
        raise WorkspaceError(
            f"{Path(str(args[0])).name} {args[1]}: {result.stderr.strip()[-350:]}"
        )
    return result.stdout


def package_archives(go, root, env, tags):
    raw = run(
        [
            go,
            "list",
            "-trimpath",
            "-deps",
            "-test",
            "-export",
            "-json",
            *(["-tags=" + ",".join(tags)] if tags else []),
            "./...",
        ],
        root,
        env,
    )
    decoder = json.JSONDecoder()
    packages = {}
    i = 0
    while i < len(raw):
        p, i = decoder.raw_decode(raw, i)
        while i < len(raw) and raw[i].isspace():
            i += 1
        package = p["ImportPath"]
        if p.get("Incomplete") or p.get("Error") or p.get("DepsErrors"):
            raise WorkspaceError(f"Incomplete package {package}")
        if package in {"unsafe", "builtin"} and not p.get("Export"):
            continue
        if not p.get("Export"):
            raise WorkspaceError(f"No compiled archive for {package}")
        if not p.get("Standard") and any(
            p.get(k)
            for k in (
                "SysoFiles",
                "CgoFiles",
                "CFiles",
                "CXXFiles",
                "MFiles",
                "FFiles",
                "SwigFiles",
                "SwigCXXFiles",
            )
        ):
            raise WorkspaceError(
                f"Opaque or foreign-code package in closure: {package}"
            )
        replacement = (p.get("Module") or {}).get("Replace") or {}
        if (
            replacement.get("Dir")
            and not replacement.get("Version")
            and not Path(replacement["Dir"]).is_relative_to(root)
        ):
            raise WorkspaceError(
                "An external filesystem replacement is outside the frozen source tree"
            )
        if package in {
            "plugin",
            "debug/elf",
            "debug/gosym",
            "debug/macho",
            "debug/pe",
        } and not p.get("ForTest"):
            raise WorkspaceError(
                "Dynamic symbol or executable lookup is outside the closed package proof"
            )
        packages[package] = p
    return packages


def build_identity(root, env, go, packages):
    settings = json.loads(
        run(
            [
                go,
                "env",
                "-json",
                "GOOS",
                "GOARCH",
                "CGO_ENABLED",
                "GOEXPERIMENT",
                "GOTOOLDIR",
                "GOROOT",
            ],
            root,
            env,
        )
    )
    tool_dir = Path(settings.pop("GOTOOLDIR"))
    go_root = Path(settings.pop("GOROOT"))
    tools = [
        tool_dir / "compile",
        tool_dir / "asm",
        *sorted((go_root / "pkg" / "include").glob("*.h")),
    ]
    identity = hashlib.sha256()
    cache = {}
    for name, pkg in sorted(packages.items()):
        files = {
            f
            for field in (
                "GoFiles",
                "SFiles",
                "HFiles",
                "CgoFiles",
                "CFiles",
                "SysoFiles",
                "EmbedFiles",
                "TestGoFiles",
                "XTestGoFiles",
                "TestEmbedFiles",
                "XTestEmbedFiles",
            )
            for f in pkg.get(field, [])
        }
        entries = []
        for file in files:
            path = Path(pkg["Dir"]) / file
            if path not in cache:
                cache[path] = hashlib.sha256(path.read_bytes()).hexdigest()
            # Generated test main paths are content-addressed in the Go cache.
            entries.append(("" if Path(file).is_absolute() else file, cache[path]))
        identity.update(json.dumps([name, sorted(entries)], ensure_ascii=True).encode())
    return {
        "settings": settings,
        "selected_inputs_sha256": identity.hexdigest(),
        "tools": {
            file.relative_to(go_root).as_posix(): sha256_file(file) for file in tools
        },
    }


def scan_symbols(stream, names):
    pattern = re.compile(
        r"\b(?:" + "|".join(re.escape(n) for n in names) + r")(?:\b|$)"
    )
    found = {n: [] for n in names}
    for line in stream:
        for m in pattern.finditer(line):
            found[m[0]].append(line.rsplit("\t", 1)[-1].strip().split()[-2:])
    return found


def read_symbols(go, archives, env, names, raw=None):
    # Scan every compiled archive even when its package is not reached by a particular application.
    with tempfile.TemporaryFile(mode="w+") as output:
        paths = sorted({p["Export"] for p in archives.values()})
        for start in range(0, len(paths), 80):
            result = subprocess.run(
                [go, "tool", "nm", *paths[start : start + 80]],
                env=env,
                stdout=output,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                timeout=180,
            )
            if result.returncode:
                raise WorkspaceError(
                    "Cannot read all compiled symbols: " + result.stderr.strip()[-300:]
                )
        output.seek(0)
        if raw is not None:
            with gzip.open(raw, "xt", encoding="utf-8", compresslevel=1) as compressed:
                shutil.copyfileobj(output, compressed)
            output.seek(0)
        return scan_symbols(output, names)


def investigate(root, functions, context, archive=None):
    by_name = defaultdict(list)
    for f in functions:
        m = re.fullmatch(r"·?([a-z][A-Za-z_0-9]*)(?:\(SB\))?", f["symbol"])
        if m and not f.get("sve_regions") and not f.get("loop_candidates"):
            by_name[m[1]].append(f)
    names = {k: v[0] for k, v in by_name.items() if len(v) == 1}
    if not names:
        return {**NONE, "reason": "No uniquely named unexported unscheduled symbols"}
    go = context.get("go") or shutil.which("go")
    if not go:
        return {**NONE, "reason": "No source Go compiler"}
    if context.get("env", {}).get("GOFLAGS") or not (root / "go.mod").is_file():
        return {
            **NONE,
            "reason": "A single Go module and unmodified build inputs are required",
        }
    native = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GOOS",
            "GOARCH",
            "GOROOT",
            "GOFLAGS",
            "GOWORK",
            "GOEXPERIMENT",
            "GO111MODULE",
        }
    }
    native.update(
        GOENV="off", GOPROXY="off", GOSUMDB="off", GOTOOLCHAIN="local", GOWORK="off"
    )
    asm, go_files, go_hits = {}, [], defaultdict(list)
    rawpattern = re.compile(
        rb"(?<![\w])(?:"
        + b"|".join(re.escape(n.encode()) for n in names)
        + rb")(?![\w])"
    )
    clone_files = []
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(n for n in subdirs if n != ".git")
        if any((Path(directory) / n).is_symlink() for n in subdirs):
            return {
                **NONE,
                "reason": "Directory symlinks fall outside the closed module proof",
            }
        for filename in sorted(files):
            f = Path(directory) / filename
            relative = f.relative_to(root).as_posix()
            if (
                f.is_symlink()
                or filename in {"go.mod", "go.work"}
                and relative != "go.mod"
                or filename == "go.work"
            ):
                return {
                    **NONE,
                    "reason": "Symlink, nested module or alternative workspace present",
                }
            clone_files.append(relative)
            if f.suffix not in {".go", ".s", ".S", ".h", ".c", ".cc", ".cpp"}:
                continue
            data = f.read_bytes()
            if not rawpattern.search(data):
                continue
            if f.suffix == ".go":
                go_files.append(relative)
                continue
            if b"/*" in data:
                for n in {m[0].decode() for m in rawpattern.finditer(data)}:
                    names.pop(n, None)
                continue
            for ln, line in enumerate(data.splitlines(keepends=True), 1):
                code = line.split(b"//", 1)[0]
                for m in rawpattern.finditer(code):
                    n = m[0].decode()
                    if n not in names:
                        continue
                    decl = re.fullmatch(
                        rb"\s*TEXT\s+\xc2\xb7"
                        + re.escape(m[0])
                        + rb"\(SB\)\s*,[^\r\n]+[\r\n]*",
                        code,
                    )
                    if not decl or names[n]["file"] != relative or n in asm:
                        names.pop(n, None)
                    else:
                        asm[n] = (relative, ln, m.start())
    ast_tool = Path(__file__).with_name("plan9-private-text") / "main.go"
    if not names:
        return {
            **NONE,
            "reason": "Assembly references, ambiguous declarations or unsupported sources",
        }
    data = (
        json.loads(
            run(
                [go, "run", str(ast_tool)],
                root,
                {**native, "GO111MODULE": "off"},
                data=json.dumps(
                    {"Root": str(root), "Files": go_files, "Names": sorted(names)}
                ),
            )
        )
        or []
    )
    for hit in data:
        go_hits[hit["Name"]].append(hit)
    names = {
        n: f
        for n, f in names.items()
        if n in asm
        and len(go_hits[n]) == 1
        and go_hits[n][0]["Kind"] == "stub"
        and Path(go_hits[n][0]["File"]).parent == Path(f["file"]).parent
    }
    report = {"status": "checked", "functions": {}, "profiles": []}
    for arch in sorted({f["goarch"] for f in names.values()}):
        group = {n: f for n, f in names.items() if f["goarch"] == arch}
        env = {
            **native,
            **context.get("env", {}),
            "GOOS": context["goos"],
            "GOARCH": arch,
        }
        with tempfile.TemporaryDirectory(prefix="plan9-private-build-") as tmp:
            copy = Path(tmp) / "module"
            for file in clone_files:
                dest = copy / file
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / file, dest)
            before = package_archives(go, copy, env, context["tags"])
            for name in ("go.mod", "go.sum"):
                orig, selected = root / name, copy / name
                if (
                    orig.is_file() != selected.is_file()
                    or orig.is_file()
                    and orig.read_bytes() != selected.read_bytes()
                ):
                    raise WorkspaceError(
                        "Original module files changed under the selected build"
                    )
            identity = build_identity(copy, env, go, before)
            attempts = {}
            for name, f in group.items():
                stub = go_hits[name][0]
                file = copy / f["file"]
                package = next(
                    (
                        k
                        for k, p in before.items()
                        if not p.get("ForTest")
                        and Path(p["Dir"]) == file.parent
                        and file.name in p.get("SFiles", [])
                        and Path(stub["File"]).name in p.get("GoFiles", [])
                    ),
                    None,
                )
                if package:
                    attempts[package + "." + name] = (name, f, stub)
            if not attempts:
                continue
            found = read_symbols(
                go,
                before,
                env,
                attempts,
                archive / (arch + "-before.nm.gz") if archive else None,
            )
            attempts = {
                k: v
                for k, v in attempts.items()
                if any(row == ["T", k] for row in found[k])
            }
            if not attempts:
                continue
            replacements = defaultdict(list)
            for name, f, stub in attempts.values():
                file, line, column = asm[name]
                original = (copy / file).read_bytes()
                offset = (
                    sum(map(len, original.splitlines(keepends=True)[: line - 1]))
                    + column
                )
                replacements[file].append((offset, name))
                replacements[stub["File"]].append((stub["Offset"], name))
            for file, edits in replacements.items():
                path = copy / file
                data = path.read_bytes()
                for offset, name in sorted(edits, reverse=True):
                    old = name.encode()
                    if data[offset : offset + len(old)] != old:
                        raise WorkspaceError("Declaration offsets changed")
                    replacement = (
                        b"plan9Closed" + hashlib.sha256(old).hexdigest()[:24].encode()
                    )
                    data = data[:offset] + replacement + data[offset + len(old) :]
                path.write_bytes(data)
            after = package_archives(go, copy, env, context["tags"])
            if sorted(after) != sorted(before):
                raise WorkspaceError(
                    "Package closure changed after renaming declarations"
                )
            renamed = {
                k.rsplit(".", 1)[0]
                + ".plan9Closed"
                + hashlib.sha256(v[0].encode()).hexdigest()[:24]: k
                for k, v in attempts.items()
            }
            symbols = read_symbols(
                go,
                after,
                env,
                [*attempts, *renamed],
                archive / (arch + "-after.nm.gz") if archive else None,
            )
            profile = {
                "definitions": {},
                "build_identity": identity,
                "goos": context["goos"],
                "goarch": arch,
                "tags": context["tags"],
                "go_sha256": hashlib.sha256(Path(go).read_bytes()).hexdigest(),
                "packages": sorted(before),
                "objects": {
                    side: {name: Path(pkg["Export"]).name for name, pkg in pkgs.items()}
                    for side, pkgs in (("before", before), ("after", after))
                },
            }
            for alternate, full in renamed.items():
                if symbols[full] or not any(
                    row == ["T", alternate] for row in symbols[alternate]
                ):
                    continue
                name, f, stub = attempts[full]
                profile["definitions"][full] = {
                    "function_id": f["id"],
                    "renamed": alternate,
                    "original_text_definitions": found[full].count(["T", full]),
                    "remaining_original_mentions": len(symbols[full]),
                    "renamed_text_definitions": symbols[alternate].count(
                        ["T", alternate]
                    ),
                }
                report["functions"][f["id"]] = {
                    "function": f["id"],
                    "kind": "package_private",
                    "reason": "Unexported Go stub and assembly TEXT are the only source mentions. The complete compiled module and test dependency closure retains no references after renaming both declarations.",
                    "sources": [
                        {"file": f["file"], "line": asm[name][1]},
                        {"file": stub["File"], "line": stub["Line"]},
                    ],
                }
            if profile["definitions"]:
                report["profiles"].append(profile)
    return report


def inspect(root, functions, context, archive=None):
    try:
        return investigate(Path(root).resolve(strict=True), functions, context, archive)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {**NONE, "reason": str(exc)}


def source_identity(root):
    digest = hashlib.sha256()
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(n for n in dirs if n != ".git")
        if any((Path(directory) / n).is_symlink() for n in dirs):
            raise WorkspaceError("Symbolic links cannot identify a closed module")
        for name in sorted(files):
            path = Path(directory) / name
            if name == ".git":
                continue
            if path.is_symlink() or not path.is_file():
                raise WorkspaceError("Only regular files can identify a closed module")
            digest.update(
                path.relative_to(root).as_posix().encode()
                + b"\x00"
                + bytes.fromhex(sha256_file(path))
            )
    return digest.hexdigest()


def context_identity(context):
    return {
        "go": context.get("go"),
        "goos": context.get("goos"),
        "goarches": sorted(context.get("goarches", [])),
        "tags": sorted(context.get("tags", [])),
        "env": context.get("env", {}),
    }


def module_source(root):
    declarations = re.findall(
        r'^\s*module[ \t]+(?:"([^"\\]+)"|`([^`]+)`|([^\s"`]+))[ \t]*(?://[^\n]*)?$',
        (root / "go.mod").read_text(),
        re.MULTILINE,
    )
    if len(declarations) != 1:
        raise WorkspaceError(
            "Identify one unambiguous Go module for the closed TEXT proof"
        )
    return next(value for value in declarations[0] if value)


def reference(root, path):
    return {"path": path.relative_to(root).as_posix(), "sha256": sha256_file(path)}


def checked_file(root, entry):
    relative = Path(entry["path"])
    path = root / relative
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or path.resolve() != path
        or not path.is_file()
        or sha256_file(path) != entry["sha256"]
    ):
        raise WorkspaceError(
            "Private TEXT evidence file is missing or changed: " + str(relative)
        )
    return path


def capture(work, source, handoff, output):
    work = Path(work).resolve(strict=True)
    source = Path(source).resolve(strict=True)
    folder = work / output
    if (
        folder.resolve() != folder
        or not folder.is_relative_to(work / "reports/plan9-private-text")
        or folder.is_relative_to(source)
        or source.is_relative_to(folder)
    ):
        raise WorkspaceError(
            "Store Stage 4 private TEXT evidence separately in reports/plan9-private-text/"
        )
    plan = read_json(handoff)
    ctx = plan["build_context"]
    active = None
    pointer = work / "asm_graph/task-plan-active.json"
    if pointer.exists():
        active = read_json(pointer)["plan"]
        task = read_json(checked_file(work, active))
        if task["handoff"] != reference(work, Path(handoff).resolve(strict=True)):
            raise WorkspaceError(
                "Acquire scope evidence against the active task plan's exact handoff"
            )
        ctx = task["build_context"]
    if not ctx.get("go") or not Path(ctx["go"]).is_absolute():
        raise WorkspaceError("Stage 4 source proof needs the locked project Go")
    folder.mkdir(parents=True, exist_ok=False)
    sources = [
        {key: f[key] for key in ("id", "file", "goarch", "symbol")}
        for f in plan["functions"]
    ]
    identity = source_identity(source)
    result = inspect(source, sources, ctx, folder)
    if identity != source_identity(source):
        raise WorkspaceError("The source tree changed during proof acquisition")
    for profile in result.get("profiles", []):
        profile["symbol_logs"] = {
            side: reference(work, folder / (profile["goarch"] + "-" + side + ".nm.gz"))
            for side in ("before", "after")
        }
    value = {
        "schema_version": 1,
        "operation": "stage4_private_text_proof",
        "acquisition_plan": active,
        "source_identity": identity,
        "build": context_identity(ctx),
        "inventory": sources,
        **result,
    }
    write_json(folder / "proof.json", value)
    return reference(work, folder / "proof.json")


@lru_cache(maxsize=8)
def read_archived_symbols(path, digest, names, objects):
    seen = set()

    def capture_lines(stream):
        for line in stream:
            # Multi-object nm output prefixes each line with an object or object(member).
            prefix = line.split(":", 1)[0].split("(", 1)[0]
            seen.add(Path(prefix).name)
            yield line

    with gzip.open(path, "rt", encoding="utf-8") as stream:
        found = scan_symbols(capture_lines(stream), names)
    if len(objects) > 1 and not set(objects) <= seen:
        raise WorkspaceError(
            "The raw symbol log omits part of the compiled package closure"
        )
    return found


def consume(work, root, functions, ctx, receipt):
    work = Path(work).resolve(strict=True)
    path = checked_file(work, receipt)
    if (
        not path.is_relative_to(work / "reports/plan9-private-text")
        or path.name != "proof.json"
    ):
        raise WorkspaceError("Use an explicit Stage 4 private TEXT proof receipt")
    record = read_json(path)
    source_digest, module = (
        (source_identity(root), module_source(root)) if isinstance(root, Path) else root
    )
    if (
        record.get("schema_version") != 1
        or record.get("operation") != "stage4_private_text_proof"
        or record.get("status") != "checked"
        or record["source_identity"] != source_digest
        or record["build"] != context_identity(ctx)
    ):
        raise WorkspaceError(
            "Private TEXT proof belongs to a different source tree or source build"
        )
    selected = {
        f["id"]: f
        for f in functions
        if not f.get("sve_regions") and not f.get("loop_candidates")
    }
    owners = {f["id"]: f for f in record["inventory"]}
    proven = {}
    for profile in record["profiles"]:
        if (
            profile["go_sha256"] != sha256_file(ctx["go"])
            or profile["goarch"] not in ctx["goarches"]
        ):
            raise WorkspaceError(
                "Private TEXT proof used another compiler or architecture"
            )
        sdk = Path(ctx["go"]).resolve().parent.parent
        for filename, checksum in profile["build_identity"]["tools"].items():
            target = sdk / filename
            if (
                target.resolve() != target
                or not target.is_relative_to(sdk)
                or sha256_file(target) != checksum
            ):
                raise WorkspaceError(
                    "The private proof uses a different source compiler, assembler or include file"
                )
        expected = profile["definitions"]
        all_names = tuple(
            sorted(set(expected) | {d["renamed"] for d in expected.values()})
        )
        symbols = {}
        for side in ("before", "after"):
            artifact = profile["symbol_logs"][side]
            log = checked_file(work, artifact)
            if log != path.parent / (profile["goarch"] + "-" + side + ".nm.gz"):
                raise WorkspaceError(
                    "Use original and counterfactual symbol logs from the same proof"
                )
            objects = profile["objects"][side]
            if sorted(objects) != profile["packages"] or not objects:
                raise WorkspaceError(
                    "Bind the original and changed archives to the complete package list"
                )
            symbols[side] = read_archived_symbols(
                log, artifact["sha256"], all_names, tuple(sorted(set(objects.values())))
            )
        for symbol, counts in expected.items():
            name = counts["function_id"]
            f = selected.get(name)
            if not f:
                continue
            owner = owners[name]
            alt = counts["renamed"]
            short = re.fullmatch(r"·?([a-z][A-Za-z_0-9]*)(?:\(SB\))?", owner["symbol"])
            directory = Path(f["file"]).parent.as_posix()
            package = module if directory == "." else module + "/" + directory
            if (
                any(f[k] != owner[k] for k in ("file", "goarch", "symbol"))
                or f["goarch"] != profile["goarch"]
                or not short
                or symbol != package + "." + short[1]
                or alt
                != symbol.rsplit(".", 1)[0]
                + ".plan9Closed"
                + hashlib.sha256(short[1].encode()).hexdigest()[:24]
            ):
                raise WorkspaceError(
                    "Private TEXT identity differs from the frozen source declaration"
                )
            n = symbols["before"][symbol].count(["T", symbol])
            new = symbols["after"][alt].count(["T", alt])
            if (
                not n
                or not new
                or n != counts["original_text_definitions"]
                or new != counts["renamed_text_definitions"]
                or symbols["after"][symbol]
                or counts["remaining_original_mentions"] != 0
            ):
                raise WorkspaceError(
                    "Original/changed archive symbol tables do not establish zero references"
                )
            row = record["functions"][name]
            if (
                row["sources"][0]["file"] != f["file"]
                or row["function"] != name
                or row["kind"] != "package_private"
            ):
                raise WorkspaceError("Proof must identify this package-private TEXT")
            proven[name] = row
    return proven


@lru_cache(maxsize=16)
def frozen_source_identity(ws, base):
    with tempfile.TemporaryDirectory(prefix="private-source-", dir=ws.root) as folder:
        root = ws.checkout(ws.commit_tree(base), Path(folder) / "src")
        return source_identity(root), module_source(root)


def verified(ws, base, functions, context, handoff):
    ids = {
        r["function"]
        for r in handoff.get("unreachable_texts", [])
        if r.get("kind") == "package_private"
    }
    if not ids:
        return {}
    receipt = handoff.get("package_private_proof")
    if not receipt:
        raise WorkspaceError(
            "Private scope requires a hash-bound, explicitly acquired Stage 4 proof"
        )
    if not ids <= functions.keys():
        raise WorkspaceError("Private proof names an unknown TEXT")
    root_id = frozen_source_identity(ws, base)
    rows = consume(ws.root, root_id, [functions[n] for n in ids], context, receipt)
    if rows.keys() != ids:
        raise WorkspaceError(
            "An already nominated, missing or changed TEXT cannot be excluded"
        )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prove"])
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--handoff", required=True, type=Path)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            capture(args.work_dir, args.project_root, args.handoff, args.output),
            indent=2,
        )
    )
