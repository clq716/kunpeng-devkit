#!/usr/bin/env python3
"""Prove that a normal external Go program reaches a selected implementation in its production tree."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from plan9_entry_trace import MARKER, elf_instruction, instruction, mapping_matches
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


def public_stack(frames, request):
    from plan9_vector_activity import frame_name

    if not frames or frames[0] != frame_name(request["site"]["symbol"]) or frames[-1] != "main.main":
        return False
    return request["entry"] in frames[:-1] and not any(frame.startswith("testing.") for frame in frames)


def entry_targets(ws, plan, function):
    from plan9_first_entry import planned_entries

    if "first_entry" in plan:
        trial = plan["first_entry"]
        if len(plan["functions"]) != 1 or plan["functions"][0]["id"] != function:
            raise WorkspaceError("Select the function proven by this first entry")
        return [({k: trial[k] for k in ("file", "symbol")}, trial["implementation"])]
    task = read_json(verify_ref(ws, plan["task_plan"]))
    target = plan["promotion_targets"][function]
    entries = planned_entries(task, plan["task_id"], function)
    if not entries:
        raise WorkspaceError("Name the ordinary business entry for each promoted implementation")
    return [({k: item[k] for k in ("file", "symbol")}, target) for item in entries]


def metadata(ws, spec):
    if set(spec) != {"resource_plan", "result_tree", "function_id", "entry", "caller", "input", "expected", "env"}:
        raise WorkspaceError("Provide the resource, tree, function, entry, public caller, input, expected output and production switches")
    plan = read_json(verify_ref(ws, spec["resource_plan"]))
    tree = ws.tree(spec["result_tree"])
    selected = [target for entry, target in entry_targets(ws, plan, spec["function_id"]) if entry == spec["entry"]]
    if len(selected) != 1 or spec["input"] not in plan["inputs"]:
        raise WorkspaceError("Bind the ordinary client to the planned business entry and a frozen differential input")
    for key in ("caller", "input", "expected"):
        verify_ref(ws, spec[key])
    env = spec["env"]
    if (not isinstance(env, dict) or any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or
            k.startswith(("PLAN9_", "GDB", "LD_", "DYLD_", "PYTHON", "OPENCODE_")) or
            k in {"GOFLAGS", "GOENV", "GOROOT", "GOARCH", "GOOS", "PATH", "HOME", "TMPDIR", "SHELL", "ENV", "BASH_ENV"} or not isinstance(v, str) or "\0" in v
            for k, v in env.items())):
        raise WorkspaceError("Only explicit production feature switches belong in a public-client run")
    return plan, tree, selected[0]


def run(cmd, cwd, env, log):
    with log.open("xb") as out:
        result = subprocess.run([str(arg) for arg in cmd], cwd=cwd, env=env, stdout=out,
                                stderr=subprocess.STDOUT, timeout=240, check=False)
    if result.returncode:
        raise WorkspaceError(f"Production client command failed ({result.returncode}), see {log}")


def module(checkout, source):
    location = (checkout / source).parent
    for folder in (location, *location.parents):
        if folder != checkout and checkout not in folder.parents:
            break
        if (folder / "go.mod").is_file():
            return folder
    raise WorkspaceError("Build the external program in the Go module that owns its public entry")


def build_pair(ws, folder, spec, plan, tree, go, driver, env, tags):
    probes = {}
    for label, revision in (("baseline", ws.commit_tree(plan["base_commit"])), ("selected", tree)):
        checkout = ws.checkout(revision, folder / label)
        root = module(checkout, spec["entry"]["file"])
        artifact = folder / (label + ".bin")
        flags = ["-tags", ",".join(tags)] if tags else []
        run([go, "build", "-trimpath", "-mod=readonly", *flags, "-o", artifact, driver],
            root, env, folder / (label + "-build.log"))
        if (ws.index_tree(checkout) != revision or ws.git("diff", "--name-only", cwd=checkout)
                or ws.git("ls-files", "--others", "--exclude-standard", cwd=checkout)):
            raise WorkspaceError("The no-overlay public build changed its clean source tree")
        probes[label] = artifact
    return probes


def package_name(ws, tree, file):
    import shlex
    current = Path(file).parent
    for path in (current, *current.parents):
        result = subprocess.run(["git", "-C", str(ws.repo), "show", tree + ":" + (path / "go.mod").as_posix()],
                                env=ws.env, capture_output=True, text=True)
        if not result.returncode:
            for line in result.stdout.splitlines():
                words = shlex.split(line, comments=True)
                if len(words) >= 2 and words[0] == "module":
                    suffix = str(current.relative_to(path))
                    return words[1] + ("/" + suffix if suffix != "." else "")
    raise WorkspaceError("Cannot resolve the production import path of the declared source file")


def trace_request(ws, folder, spec, spec_ref, tree, target):
    entry = spec["entry"]
    site = instruction((folder / "linked.log").read_text(), package_name(ws, tree, target["file"]), target)
    site["file_offset"], word = elf_instruction(folder / "selected.bin", site["address"])
    if word != site["word"]:
        raise WorkspaceError("The production ELF differs from its assembly listing")
    return {"public_program": True, "spec_sha256": spec_ref["sha256"], "result_tree": tree,
            "input_path": str(verify_ref(ws, spec["input"])), "input_sha256": spec["input"]["sha256"], "site": site, "entry": package_name(ws, tree, entry["file"]) + "." + entry["symbol"],
            "binary_sha256": sha256_file(folder / "selected.bin")}


def measure(ws, specification, output):
    spec_ref = ref(ws, specification)
    spec = read_json(verify_ref(ws, spec_ref))
    plan, tree, target = metadata(ws, spec)
    go = Path(plan["go"]).resolve(strict=True)
    folder = ws.fresh_path(output)
    if ws.repo == folder or ws.repo in folder.parents:
        raise WorkspaceError("Archive the ordinary public application outside the project")
    folder.mkdir(parents=True)
    env = {key: ws.env[key] for key in ("PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE") if key in ws.env}
    context = read_json(verify_ref(ws, plan["task_plan"]))["build_context"]
    if context["goos"] != "linux" or plan["toolchain"]["target"] != "linux/arm64":
        raise WorkspaceError("Run the external ARM64 client natively on its measured target")
    env.update(GOROOT=str(go.parent.parent), GOMAXPROCS="1", GOENV="off", GOWORK="off",
               GOFLAGS="", GOOS=context["goos"], GOARCH="arm64")
    env.update({k: v for k, v in context["env"].items() if k in {"CGO_ENABLED", "GOARM64", "GOEXPERIMENT"}})
    driver = folder / "main.go"
    shutil.copyfile(verify_ref(ws, spec["caller"]), driver)
    audit = Path(__file__).with_name("plan9-public-caller") / "main.go"
    run([go, "run", audit, "--", driver], folder, {**env, "GO111MODULE": "off"}, folder / "caller-check.log")
    binaries = build_pair(ws, folder, spec, plan, tree, go, driver, env, context["tags"])
    data = verify_ref(ws, spec["input"])
    runtime = {k: env[k] for k in ("PATH", "HOME", "GOMAXPROCS") if k in env}
    run([binaries["baseline"], data, folder / "baseline.out"], folder, runtime, folder / "baseline-run.log")
    if not (folder / "baseline.out").is_file():
        raise WorkspaceError("The same ordinary client must run on the original public API")
    paths = ["caller-check.log", "main.go", "baseline.bin", "baseline-build.log", "baseline-run.log", "baseline.out",
             "selected.bin", "selected-build.log"]
    if plan.get("initialization"):
        import plan9_scalar_lifecycle as lifecycle
        from plan9_runtime import measured_target, run_context
        observed = measured_target()
        if observed != run_context(ws.root, plan.get("runtime_context"))[1]["target"]:
            raise WorkspaceError("Run the ordinary lifecycle witness on its frozen native target")
        lifecycle.record(ws, folder, plan, spec, target, spec_ref, env, runtime)
        paths.extend(lifecycle.paths())
    else:
        from plan9_resources import asm_symbol_name
        symbol = package_name(ws, tree, target["file"]) + "." + asm_symbol_name(target["symbol"])
        run([go, "tool", "objdump", "-s", "^" + re.escape(symbol) + r"(\.abi\d+)?$", binaries["selected"]],
            folder, env, folder / "linked.log")
        req = folder / "activation-request.json"
        write_json(req, trace_request(ws, folder, spec, spec_ref, tree, target))
        tracer = Path(__file__).with_name("plan9_entry_trace.py")
        run(["gdb", "-nx", "-nh", "--batch", "-ex", "set startup-with-shell off", "-x", tracer, "--args",
             binaries["selected"], data, folder / "selected.out"], folder,
            {**runtime, **spec["env"], "PLAN9_FIRST_ENTRY_REQUEST": str(req)}, folder / "debug.log")
        paths.extend(["selected.out", "linked.log", "debug.log", "activation-request.json", "activation-pc.json"])
    receipt = folder / "production.json"
    record = {"spec": spec_ref, "runtime_context": plan.get("runtime_context"), "go_sha256": sha256_file(go),
              "files": {n: ref(ws, folder/n) for n in paths}}
    if plan.get("initialization"):
        record["measured_target"] = observed
    checked(ws, folder, record, spec["resource_plan"], tree, spec["function_id"], spec["entry"])
    write_json(receipt, record)
    return ref(ws, receipt)


def checked(ws, folder, record, resource, tree, function, entry):
    spec = read_json(verify_ref(ws, record["spec"]))
    plan, proven_tree, target = metadata(ws, spec)
    if (resource != spec["resource_plan"] or tree != proven_tree or function != spec["function_id"] or entry != spec["entry"]
            or record["runtime_context"] != plan.get("runtime_context") or record["go_sha256"] != sha256_file(plan["go"])
            or record["go_sha256"] != plan["toolchain"]["binary_sha256"]):
        raise WorkspaceError("The public client proved another plan, tree, toolchain, function or business entry")
    files = {n: verify_ref(ws, v) for n, v in record["files"].items()}
    required = {"caller-check.log", "main.go", "baseline.bin", "baseline-build.log", "baseline-run.log", "baseline.out",
                "selected.bin", "selected-build.log"}
    if plan.get("initialization"):
        import plan9_scalar_lifecycle as lifecycle
        required.update(lifecycle.paths())
    else:
        required.update(("selected.out", "linked.log", "debug.log", "activation-request.json", "activation-pc.json"))
    if set(files) != required or any(path != folder/n for n, path in files.items()):
        raise WorkspaceError("Keep the complete clean build, application and debugger evidence together")
    for name, wanted in [("baseline", ws.commit_tree(plan["base_commit"])), ("selected", proven_tree)]:
        checkout = folder / name
        if (ws.index_tree(checkout) != wanted or ws.git("diff", "--name-only", cwd=checkout)
                or ws.git("ls-files", "--others", "--exclude-standard", cwd=checkout)):
            raise WorkspaceError("The archived external application checkout differs from its sealed production tree")
    if plan.get("initialization"):
        from plan9_runtime import run_context
        if record.get("measured_target") != run_context(ws.root, plan.get("runtime_context"))[1]["target"]:
            raise WorkspaceError("The lifecycle witness was not taken on the frozen target")
        if sha256_file(files["main.go"]) != spec["caller"]["sha256"]:
            raise WorkspaceError("The ordinary client differs from its frozen source")
        lifecycle.validate(ws, folder, plan, spec, target, record["spec"])
        return spec
    req = trace_request(ws, folder, spec, record["spec"], tree, target)
    hit = read_json(files["activation-pc.json"])
    markers = [line[len(MARKER):] for line in files["debug.log"].read_text().splitlines() if line.startswith(MARKER)]
    if (sha256_file(files["main.go"]) != spec["caller"]["sha256"] or sha256_file(files["selected.out"]) != spec["expected"]["sha256"]
            or req != read_json(files["activation-request.json"]) or hit.get("binary_sha256") != req["binary_sha256"]
            or hit.get("public_request_sha256") != sha256_file(files["activation-request.json"])
            or markers != [sha256_file(files["activation-pc.json"])] or hit.get("exit_code") != 0
            or hit.get("word") != req["site"]["word"] or hit.get("symbol") != req["site"]["symbol"]
            or hit.get("pc") != hit.get("symbol_address") or not mapping_matches(hit.get("mapping"), hit.get("pc"), req["site"]["file_offset"])
            or type(hit.get("next_pc")) != int or hit["next_pc"] <= 0 or hit["next_pc"] == hit.get("pc")
            or not public_stack(hit.get("frames", []), req)):
        raise WorkspaceError("The ordinary public client must execute the selected code and produce the expected result")
    return spec


def dispatch_key(resource, tree, function, entry):
    return resource["path"], resource["sha256"], tree, function, entry["file"], entry["symbol"]


def receipt_catalog(ws):
    """Index small receipt headers once. Includes earlier runs using a custom output directory."""
    catalog = {}
    for location, dirs, files in os.walk(ws.root):
        if Path(location) != ws.root and (".git" in dirs or Path(location) == ws.repo):
            dirs.clear()
            continue
        if "production.json" not in files:
            continue
        path = Path(location) / "production.json"
        try:
            receipt = read_json(path)
            spec = read_json(verify_ref(ws, receipt["spec"]))
            key = dispatch_key(spec["resource_plan"], spec["result_tree"], spec["function_id"], spec["entry"])
            catalog.setdefault(key, []).append(ref(ws, path))
        except (KeyError, OSError, ValueError, TypeError):
            # Unrelated JSON or obsolete evidence cannot satisfy any obligation.
            continue
    return catalog


def find_dispatch(ws, catalog, resource, tree, function, entry):
    """Use only a successful, content-verified application from this revision, tree and public entry."""
    key = dispatch_key(resource, tree, function, entry)
    problem = ""
    for reference in sorted(catalog.get(key, []), key=lambda item: item["path"]):
        try:
            path = verify_ref(ws, reference)
            checked(ws, path.parent, read_json(path), resource, tree, function, entry)
        except (KeyError, OSError, TypeError, ValueError) as error:
            problem = str(error)
            continue
        return reference
    raise WorkspaceError("Run plan9_public_dispatch.py with this resource_plan, result_tree, function_id and entry"
                         + (". Archived public evidence failed verification: " + problem if problem else ""))


def require(ws, references, resource, tree, plan):
    if not isinstance(references, list):
        raise WorkspaceError("Provide production_dispatch receipts for each selected public implementation")
    wanted = {(f["id"], e["file"], e["symbol"]) for f in plan["functions"] for e, _ in entry_targets(ws, plan, f["id"])}
    found = set()
    for reference in references:
        path = verify_ref(ws, reference)
        if path.name != "production.json" or ws.repo == path.parent or ws.repo in path.parents:
            raise WorkspaceError("Use an archived external production client receipt")
        record = read_json(path)
        spec = read_json(verify_ref(ws, record["spec"]))
        if spec["resource_plan"] != resource:
            continue
        entry = spec["entry"]
        checked(ws, path.parent, record, resource, tree, spec["function_id"], entry)
        found.add((spec["function_id"], entry["file"], entry["symbol"]))
    if not wanted <= found:
        raise WorkspaceError("Missing no-overlay public-client activation for the selected production tree: " + str(sorted(wanted-found)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("work-dir", "repo", "spec", "output"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(measure(Workspace(args.work_dir, args.repo), args.spec, args.output)))
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"plan9_public_dispatch: {error}\n")
