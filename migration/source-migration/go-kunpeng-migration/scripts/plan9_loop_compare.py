#!/usr/bin/env python3
"""Stage 4 short comparison of three implementations at one production entry."""

import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import platform
import re
import shlex
from statistics import median
import subprocess
import sys
import tempfile

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_entry_bench import checked_package, execute, selection_pattern
from plan9_replay import fingerprint, in_directory, replace_project_path
from plan9_templates import Plan9Error
from plan9_verify import add_overlays, benchmark_samples, ensure_tree, test_results, verify_go_environment
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


DIGEST = re.compile(r"[0-9a-f]{64}")
CONTROL_ENV = {"PLAN9_ENTRY_INPUT", "PLAN9_LOOP_EFFECTS", "PLAN9_LOOP_CHILDREN", "PLAN9_LOOP_TRACE",
               "GOOS", "GOARCH", "GOFLAGS", "GOROOT", "GOMAXPROCS", "GOTOOLCHAIN"}


def modes(spec):
    return ("original", "local", "whole") if spec["local_region_ids"] else ("original", "whole")


def names(items, field, *, empty=False):
    if (not isinstance(items, list) or not (items or empty)
            or not all(isinstance(item, str) and item.strip() for item in items)
            or len(items) != len(set(items))):
        raise WorkspaceError("Expected distinct names for " + field)
    return items


def load(ws, spec_ref):
    spec = read_json(verify_ref(ws, spec_ref))
    ws.tree(spec["result_tree"])
    if any(not isinstance(spec.get(key), str) or not spec[key].strip()
           for key in ("function_id", "region_id", "entry", "package")):
        raise WorkspaceError("Bind the complete loop to its source and real entry")
    names(spec["local_region_ids"], "local_region_ids", empty=True)
    names(spec["effects"], "effects")
    for field in ("require_sve", "require_neon"):
        required = names(spec.get(field, []), field, empty=True)
        if not set(required) <= set(modes(spec)) - {"original"}:
            raise WorkspaceError("Declare only scheduled local or whole routes for " + field)
    if (not re.fullmatch(r"Test\w+", spec["test"]) or not re.fullmatch(r"Benchmark[\w/.-]+", spec["benchmark"])
            or not re.fullmatch(r"[A-Za-z_]\w*", spec["switch_env"]) or spec["switch_env"] in CONTROL_ENV):
        raise WorkspaceError("Select named Go drivers and a dedicated host switch")
    verify_ref(ws, spec["input"])
    for overlay in spec.get("overlays", []):
        verify_ref(ws, overlay["source"])
    if spec.get("attempt"):
        verify_ref(ws, spec["attempt"])
    if spec.get("archive"):
        verify_ref(ws, spec["archive"])
    return spec


def trial(path, spec, mode):
    test = spec["test"]
    records = []
    for line in path.read_text().splitlines():
        item = json.loads(line)
        if item.get("Test") == test and item.get("Action") == "output":
            text = item.get("Output", "")
            if "PLAN9_LOOP_TRIAL " in text:
                records.append(json.loads(text.split("PLAN9_LOOP_TRIAL ", 1)[1]))
    if len(records) != 1 or not test_results(path, [test])[1]:
        raise WorkspaceError("Require a passing differential with exactly one loop observation for " + mode)
    row = records[0]
    if (row.get("entry") != spec["entry"] or row.get("mode") != mode
            or row.get("input_sha256") != spec["input"]["sha256"]
            or any(not DIGEST.fullmatch(str(row.get(k))) for k in ("output_sha256", "state_sha256"))
            or type(row.get("consumed")) is not int or row["consumed"] < 0
            or type(row.get("vector_units")) is not int or row["vector_units"] < 0
            or type(row.get("local_units")) is not int or row["local_units"] < 0):
        raise WorkspaceError("Wrong workload, dispatch or missing observable output/state in " + mode)
    neon = row.get("neon_units", 0)
    if (type(neon) is not int or not 0 <= neon <= row["vector_units"] or mode == "original" and row["vector_units"]
            or mode in spec.get("require_neon", []) and not neon
            or mode in spec.get("require_sve", []) and row["vector_units"] == neon):
        raise WorkspaceError("Expected evidence for the candidate's actual vector work in " + mode)
    if (mode == "original" and row["local_units"]) or (mode == "local" and not row["local_units"]):
        raise WorkspaceError("The local computation must process actual work only on its active route")
    if mode in ("local", "original"):
        children = names(row["local_region_ids"], "observed local_region_ids", empty=True)
        expected = spec["local_region_ids"] if mode == "local" else []
        if set(children) != set(expected):
            raise WorkspaceError("The local alternatives did not run at the frozen entry: " + mode)
    return row


def check_trials(ws, spec, trials):
    if set(trials) != set(modes(spec)):
        raise WorkspaceError("Compare original, local and complete-loop routes")
    rows = {m: trial(verify_ref(ws, trials[m]), spec, m) for m in modes(spec)}
    for key in ("output_sha256", "state_sha256", "consumed"):
        if len({row[key] for row in rows.values()}) != 1:
            raise WorkspaceError("Same-entry differential disagrees on " + key)
    # Capture at the outer call return BEFORE any caller-side repair or continuation.
    # The separately dispatched original computes its checkpoint at the same logical boundary.
    fields = set(spec["effects"])
    snapshots = {}
    for mode in ("original", "whole"):
        snap = rows[mode].get("checkpoint")
        if (not isinstance(snap, dict) or type(snap.get("iterations")) is not int
                or snap["iterations"] < 2 or type(snap.get("progress")) is not int or snap["progress"] <= 0):
            raise WorkspaceError("The complete loop must commit multiple items before returning to the caller")
        for key in ("before", "after"):
            values = snap.get(key)
            if (not isinstance(values, dict) or set(values) != fields
                    or not all(DIGEST.fullmatch(str(value)) for value in values.values())):
                raise WorkspaceError("Missing observed commit state at the " + mode + " loop boundary")
        snapshots[mode] = {key: snap[key] for key in ("iterations", "progress", "before", "after")}
    if snapshots["whole"] != snapshots["original"]:
        raise WorkspaceError("Complete-loop committed state or continuation differs from the original at its return")
    if snapshots["whole"]["before"] == snapshots["whole"]["after"]:
        raise WorkspaceError("No parent-only effect was committed before the complete loop returned")
    return rows


def native_machine(path):
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[:6] != b"\x7fELF\x02\x01":
        raise WorkspaceError("Expected a native little-endian 64-bit Linux Go binary")
    arch = {62: "amd64", 183: "arm64"}.get(int.from_bytes(header[18:20], "little"))
    if not arch:
        raise WorkspaceError("The comparison binary is not ARM64 or the native amd64 regression host")
    return arch


def benchmark(path, name, size):
    lines = [line.split() for line in path.read_text().splitlines()
             if line.startswith("Benchmark") and len(line.split()) > 1]
    if len(lines) != 1:
        raise WorkspaceError("Expected one sample for the frozen benchmark")
    label = lines[0][0]
    if re.sub(r"-\d+$", "", label) != name:
        raise WorkspaceError("Wrong business benchmark: " + label)
    timing, = benchmark_samples(path, label, only=True)
    metrics = dict(zip(lines[0][3::2], lines[0][2::2]))
    if timing <= 0 or float(metrics.get("input-B/op", -1)) != size:
        raise WorkspaceError("Report the processed input size per operation as input-B/op")
    return timing


def checked_measurement(ws, receipt, spec, *, goarch=None):
    binary = verify_ref(ws, receipt["binary"])
    actual_arch = native_machine(binary)
    if ((goarch and actual_arch != goarch) or receipt.get("goarch") != actual_arch
            or receipt.get("goos") != "linux" or receipt.get("kind") != "complete_loop_comparison"):
        raise WorkspaceError("Incompatible native comparison environment")
    verify_ref(ws, receipt["build"])
    size = verify_ref(ws, spec["input"]).stat().st_size
    if type(receipt["samples"]) is not int or receipt["samples"] < 1:
        raise WorkspaceError("Missing an independent timing sample for each route")
    check_trials(ws, spec, receipt["trials"])
    runs = receipt["runs"]
    routes = modes(spec)
    expected = [m for i in range(receipt["samples"]) for m in (routes if i % 2 == 0 else routes[::-1])]
    if [r["mode"] for r in runs] != expected or len({r["log"]["path"] for r in runs}) != len(runs):
        raise WorkspaceError("Incomplete interleaved original/local/whole measurements")
    times = {m: [] for m in modes(spec)}
    for run in runs:
        times[run["mode"]].append(benchmark(verify_ref(ws, run["log"]), spec["benchmark"], size))
    medians = {m: median(t) for m, t in times.items()}
    return {"median_ns_op": medians,
            "change_percent": {a + "_vs_" + b: round((medians[a] / medians[b] - 1) * 100, 3)
                               for a, b in (("whole", "local"), ("whole", "original"), ("local", "original"))
                               if a in medians and b in medians}}


def validate(ws, receipt_ref, *, function_id, region_id, result_tree, entry, child_ids, effect_ids,
             attempt=None, require_sve=(), require_neon=(), goarch=None, go_sha256=None, archive_ref=None):
    """Re-read raw output against the active parent, frozen implementation and exclusive source effects."""
    receipt = read_json(verify_ref(ws, receipt_ref))
    spec = load(ws, receipt["spec"])
    if (spec["function_id"] != function_id or spec["region_id"] != region_id or spec["result_tree"] != result_tree
            or spec["entry"] != entry or set(spec["local_region_ids"]) != set(child_ids)
            or not set(spec["effects"]) <= set(effect_ids) or not set(require_sve) <= set(spec.get("require_sve", []))
            or not set(require_neon) <= set(spec.get("require_neon", []))
            or attempt is not None and spec.get("attempt") != attempt
            or go_sha256 and receipt.get("go_sha256") != go_sha256
            or archive_ref is not None and spec.get("archive") != archive_ref):
        raise WorkspaceError("Comparison differs from the archived parent, children, exclusive effects or toolchain")
    if archive_ref:
        archive, tags = archive_context(ws, spec)
        if receipt.get("toolchain") != archive["toolchain"] or receipt.get("tags") != tags:
            raise WorkspaceError("Loop comparison build settings differ from the archived implementation")
    observed = checked_measurement(ws, receipt, spec, goarch=goarch)
    if any(receipt.get(key) != value for key, value in observed.items()):
        raise WorkspaceError("Saved comparison summary differs from its raw timed samples")
    return observed


def archive_context(ws, spec):
    archive = read_json(verify_ref(ws, spec["archive"]))
    resource_plan = read_json(verify_ref(ws, archive["resources"]["plan"]))
    task_plan = read_json(verify_ref(ws, resource_plan["task_plan"]))
    if archive.get("status") != "recorded" or archive["result_tree"] != spec["result_tree"]:
        raise WorkspaceError("Measure the exact recorded complete-loop implementation tree")
    return archive, task_plan["build_context"]["tags"]


def build_options(ws, spec, go, checkout, cwd, env, timeout):
    if not spec.get("archive"):
        tags = spec.get("tags", [])
        return None, tags, ["-tags=" + ",".join(tags)] if tags else []
    archive, tags = archive_context(ws, spec)
    old_root = archive["source_root"]
    settings = {key: replace_project_path(value, old_root, checkout)
                for key, value in archive["build_env"].items()}
    asmflags = [replace_project_path(flag, old_root, checkout) for flag in archive["asmflags"]]
    asm_cwd = in_directory(checkout, archive["build_cwd"])
    identity, context = fingerprint(go, asm_cwd, asmflags, archive["toolchain_flavor"], checkout, settings)
    if identity != archive["toolchain"] or env["GOARCH"] != "arm64":
        raise WorkspaceError("Run the archived complete-loop build with its recorded native ARM64 toolchain")
    env.update(settings)
    # Apply the effective environment of the verified fingerprint to the actual build as well.
    env.update({key: replace_project_path(value, "@PROJECT_ROOT@", checkout)
                for key, value in identity["build_env"].items()})
    env["GOROOT"] = context["goroot"]
    effective = json.loads(subprocess.check_output(
        [go, "env", "-json", "GOWORK", "GOMOD", "GOFLAGS", "GOARCH", "GOOS"], cwd=cwd, env=env,
        timeout=timeout, text=True))
    verify_go_environment(ws, checkout, cwd, {}, effective, "arm64")
    flags = ["-tags=" + ",".join(tags)] if tags else []
    if asmflags:
        package = subprocess.check_output([go, "list", *flags, "."], cwd=asm_cwd, env=env,
                                           text=True, timeout=timeout).strip()
        flags.append("-asmflags=" + package + "=" + shlex.join(asmflags))
    return identity, tags, flags


def run(ws, args):
    if platform.system() != "Linux" or args.samples < 1 or args.timeout < 1:
        raise WorkspaceError("Use a native Linux host, positive samples and a positive timeout")
    spec_ref = ref(ws, args.spec)
    spec = load(ws, spec_ref)
    output = ws.fresh_path(args.output)
    if output.is_relative_to(ws.repo):
        raise WorkspaceError("Keep comparison artifacts outside the candidate checkout")
    output.mkdir(parents=True)
    try:
        go = args.go.resolve(strict=True)
        go_digest = sha256_file(go)
        env = {k: v for k, v in ws.env.items() if k not in CONTROL_ENV and k != spec["switch_env"]}
        env.update(GOTOOLCHAIN="local", GOWORK="off", GOMAXPROCS="1")
        goos, goarch = subprocess.check_output([go, "env", "GOHOSTOS", "GOHOSTARCH"], env=env,
                                                text=True, timeout=args.timeout).split()
        env.update(GOOS=goos, GOARCH=goarch, PLAN9_ENTRY_INPUT=str(verify_ref(ws, spec["input"])))
        with tempfile.TemporaryDirectory(dir=output, prefix=".build-") as temp:
            checkout = ws.checkout(spec["result_tree"], Path(temp) / "checkout")
            overlays = add_overlays(ws, checkout, spec)
            cwd = checked_package(checkout, spec["package"])
            binary = output / "entry.test"
            identity, tags, build_args = build_options(ws, spec, go, checkout, cwd, env, args.timeout)
            execute([go, "test", "-c", *build_args, "-o", binary, "."], cwd, env, output / "build.log", args.timeout)
            if native_machine(binary) != goarch or goos != "linux":
                raise WorkspaceError("Run all routes on the native host with one ELF")
            trials = {}
            routes = modes(spec)
            diagnostic = {**env, "PLAN9_LOOP_TRACE": "1", "PLAN9_LOOP_CHILDREN": " ".join(spec["local_region_ids"]),
                          "PLAN9_LOOP_EFFECTS": " ".join(spec["effects"])}
            for mode in routes:
                path = output / (mode + ".jsonl")
                execute([go, "tool", "test2json", "-p", spec["package"], binary, "-test.v", "-test.count=1",
                         "-test.run=" + selection_pattern(spec["test"])], cwd, {**diagnostic, spec["switch_env"]: mode},
                        path, args.timeout)
                trials[mode] = ref(ws, path)
            check_trials(ws, spec, trials)
            runs = []
            for index in range(args.samples):
                for mode in (routes if index % 2 == 0 else routes[::-1]):
                    path = output / f"{mode}-{index + 1}.log"
                    execute([binary, "-test.run=^$", "-test.bench=" + selection_pattern(spec["benchmark"]),
                             "-test.count=1", "-test.benchtime=" + args.benchtime], cwd,
                            {**env, spec["switch_env"]: mode}, path, args.timeout)
                    runs.append({"mode": mode, "log": ref(ws, path)})
            ensure_tree(ws, checkout, spec["result_tree"], overlays)
        if go_digest != sha256_file(go) or spec != load(ws, spec_ref):
            raise WorkspaceError("Comparison inputs changed during execution")
        receipt = {"schema_version": 1, "kind": "complete_loop_comparison", "spec": spec_ref,
                   "goos": goos, "goarch": goarch, "go_sha256": go_digest, "host": platform.node(),
                   "binary": ref(ws, binary), "build": ref(ws, output / "build.log"), "trials": trials,
                   "samples": args.samples, "benchtime": args.benchtime, "runs": runs}
        if identity:
            receipt.update(toolchain=identity, tags=tags)
        receipt.update(checked_measurement(ws, receipt, spec))
        path = output / "receipt.json"
        write_json(path, receipt)
        return {"receipt": ref(ws, path), "median_ns_op": receipt["median_ns_op"],
                "change_percent": receipt["change_percent"], "goarch": goarch}
    except (OSError, ValueError, KeyError, TypeError, Plan9Error, subprocess.SubprocessError) as error:
        write_json(output / "failure.json", {"spec": spec_ref, "error": str(error)})
        raise


def run_prepared(ws, folder, spec_path, go, *, retry=False):
    """Resume only this archived loop's prepared short trial; never replace an attempt."""
    folder, spec_path = ws.path(folder), ws.path(spec_path)
    if not spec_path.is_file():
        return None
    if folder.is_relative_to(ws.repo):
        raise WorkspaceError("Store complete-loop trials outside the candidate checkout")
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".comparison.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = spec_path.read_bytes()
        key = hashlib.sha256(data).hexdigest()
        # Pin the exact spec bytes. Future corrections to spec.json cannot orphan a valid receipt.
        specs = ws.path(folder / ".specs")
        specs.mkdir(exist_ok=True)
        pinned = specs / (key + ".json")
        if not pinned.exists():
            with tempfile.NamedTemporaryFile(dir=specs, delete=False) as stream:
                stream.write(data)
                temporary = Path(stream.name)
            temporary.replace(pinned)
        pin = ref(ws, pinned)
        if pin["sha256"] != key:
            raise WorkspaceError("Frozen comparison spec was modified: " + str(pinned))
        prior = sorted(folder.glob(key + "-retry-*"))
        if (folder / key).is_dir():
            prior.insert(0, folder / key)
        problems = []
        for previous in prior:
            saved = previous / "receipt.json"
            failure = previous / "failure.json"
            try:
                if saved.is_file():
                    archive = read_json(saved)
                    if archive["spec"] != pin:
                        raise WorkspaceError("Saved comparison uses a different prepared spec")
                    spec = load(ws, pin)
                    receipt_ref = ref(ws, saved)
                    results = validate(ws, receipt_ref, function_id=spec["function_id"], region_id=spec["region_id"],
                                       result_tree=spec["result_tree"], entry=spec["entry"],
                                       child_ids=spec["local_region_ids"], effect_ids=spec["effects"],
                                       goarch="arm64" if spec.get("archive") else None,
                                       archive_ref=spec.get("archive"), go_sha256=sha256_file(go))
                    return {"receipt": receipt_ref, **results, "goarch": archive["goarch"]}
                if failure.is_file():
                    raise WorkspaceError(read_json(failure)["error"])
                raise WorkspaceError("Interrupted or incomplete comparison")
            except (KeyError, OSError, TypeError, ValueError) as error:
                problems.append(f"{previous}: {error}")
        if problems and not retry:
            raise WorkspaceError(problems[-1])
        output = folder / (f"{key}-retry-{len(prior):04d}" if prior else key)
        native = platform.system() == "Linux" and platform.machine() in ("arm64", "aarch64")
        try:
            if not native and read_json(pinned).get("archive"):
                reason = "The archived comparison requires a native Linux/ARM64 host"
                note = specs / (key + ".requires-arm64.json")
                if not note.exists():
                    write_json(note, {"spec": pin, "error": reason})
            else:
                return run(ws, argparse.Namespace(spec=pinned, output=output, go=Path(go),
                                              samples=3, benchtime="80ms", timeout=180))
        except (OSError, ValueError, KeyError, TypeError, Plan9Error, subprocess.SubprocessError) as error:
            output.mkdir(exist_ok=True)
            failure = output / "failure.json"
            if not failure.exists():
                write_json(failure, {"spec": pin, "error": str(error)})
            raise WorkspaceError(f"{failure}: {error}") from error
        raise WorkspaceError(reason + ": " + str(note))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["run"])
    for option in ("work-dir", "repo", "spec", "output", "go"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--benchtime", default="80ms")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    try:
        print(json.dumps(run(Workspace(args.work_dir, args.repo), args), indent=2))
    except (OSError, ValueError, KeyError, TypeError, Plan9Error, subprocess.SubprocessError) as error:
        parser.exit(2, f"plan9_loop_compare: {error}\n")


if __name__ == "__main__":
    main()
