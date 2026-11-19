"""Reuse an executed formal entry benchmark only under the same measured conditions."""

import errno
import json
import os
from pathlib import Path
import shutil
import sys

from plan9_assertion_reuse import digest, native_context
from plan9_workspace import WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


CONTEXT = "PLAN9_BENCH_RESUME_CONTEXT"
SOURCE = "PLAN9_BENCH_RESUME_SOURCE"
SCRATCH = "PLAN9_BENCH_RESUME_SCRATCH"
MISS = (OSError, ValueError, KeyError, TypeError, IndexError)


def cpu_frequency_policy(cpus, root=Path("/sys/devices/system/cpu")):
    """Compare configured limits on the measured CPUs; instantaneous clock speeds vary within a run."""
    paths = {(root / f"cpu{cpu}" / "cpufreq").resolve() for cpu in cpus}
    controls = [root / "cpufreq" / "boost"]
    for path in sorted(paths):
        if path.is_dir():
            controls.extend(path / name for name in ("scaling_driver", "scaling_governor", "scaling_min_freq",
                                                       "scaling_max_freq", "energy_performance_preference"))
    result = {}
    for path in controls:
        try:
            result[str(path)] = path.read_text().strip()
        except FileNotFoundError:
            continue
    return result


def identity(env, workspace, args, binary, spec, go, benchstat):
    """Run inside the driver's affinity/environment wrapper, before measuring either mode."""
    parent = env.pop(CONTEXT, None)
    scratch_data = env.pop(SCRATCH, "{}")
    if not parent:
        return None
    host = native_context()
    if host is None:
        return None
    scratch = json.loads(scratch_data)
    runtime = {k: v for k, v in env.items() if k not in scratch or v != scratch[k]}
    if runtime.get("PWD") == str(Path.cwd()) and Path.cwd().is_relative_to(workspace.repo):
        runtime["PWD"] = {"checkout": Path.cwd().relative_to(workspace.repo).as_posix()}
    try:
        frequency_policy = cpu_frequency_policy(os.sched_getaffinity(0))
        tools = {str(path): sha256_file(path) for path in
                 (sys.executable, __file__, Path(__file__).with_name("plan9_entry_bench.py"))}
    except OSError:
        return None
    return digest({"version": 1, "verification": parent, "host": host, "frequency_policy": frequency_policy,
                   "env": runtime, "tools": tools,
                   "go": [str(args.go.resolve()), go],
                   "benchstat": [str(benchstat), args.benchstat_sha256, args.benchstat_version],
                   "binary": binary["sha256"], "workload_spec": spec, "package": args.package,
                   "samples": args.samples, "benchtime": args.benchtime, "timeout": args.timeout})


def original(ws, origin, required, details, result, tree, go):
    """Recheck the originally passing row even if its coverage sibling failed."""
    from plan9_verify import driver_summary, local_path

    receipt = read_json(verify_ref(ws, origin["receipt"]))
    name = required["id"]
    rows = [row for row in receipt["checks"] if row["id"] == name]
    proposal = read_json(verify_ref(ws, receipt["proposal"]))
    spec = read_json(verify_ref(ws, receipt["spec"]))
    if (receipt.get("schema_version") != 1 or receipt["result_tree"] != tree or len(rows) != 1
            or proposal["result_tree"] != tree or required not in proposal["required_checks"]
            or spec["checks"][name] != details or spec["go"]["sha256"] != go):
        raise WorkspaceError("Previous benchmark has a different tree or check")
    row = rows[0]
    directory = ws.path(receipt["evidence_dir"]) / name
    if (row["kind"] != "performance" or row["status"] != "pass" or row["exit_code"] != 0
            or row["build_exit_code"] != 0 or not result.get("benchmark_identity")
            or row.get("benchmark_identity") != result["benchmark_identity"]
            or row["binary"]["sha256"] != result["binary"]["sha256"]
            or verify_ref(ws, row["binary"]) != directory / "project.test"
            or verify_ref(ws, row["go_env"]) != directory / "go-env.json"
            or verify_ref(ws, row["log"]) != directory / "run.log"
            or verify_ref(ws, row["build_log"]) != directory / "build.log"):
        raise WorkspaceError("Previous benchmark did not pass under these verification conditions")
    expected = [local_path(directory, name) for name in details["artifacts"]]
    if [verify_ref(ws, item) for item in row["artifacts"]] != expected:
        raise WorkspaceError("Original benchmark artifacts do not match their declared set")
    path = verify_ref(ws, origin["summary"])
    summary = read_json(path)
    if (row["summary"]["artifact"] != origin["summary"] or path != local_path(directory, details["summary"])
            or "benchmark_origin" in summary or not summary.get("sampling_identity")):
        raise WorkspaceError("Expected the original measurement from this verification check")
    if row["summary"] != driver_summary(ws, required, details, row, directory, tree, go):
        raise WorkspaceError("Original benchmark summary differs from its raw samples")
    return summary


def driver_tools(argv, cwd, effective):
    # Bind launcher and wrapper contents as well as their argv. Shell snippets and
    # flags are already in the check identity. Runtime changes are checked inside prebuilt.
    tools = {}
    for arg in argv:
        if not arg or arg.startswith(("-", "@")):
            continue
        path = cwd / arg
        try:
            if path.is_file():
                tools[arg] = sha256_file(path)
        except OSError as exc:
            # A long literal shell program need not be a legal filename.
            if exc.errno != errno.ENAMETOOLONG:
                return None
    test2json = Path(effective["GOTOOLDIR"]) / "test2json"
    if test2json.is_file():
        try:
            tools["go tool test2json"] = sha256_file(test2json)
        except OSError:
            return None
    return tools


def previous_source(ws, previous, required, details, result, tree, go):
    if not previous or not result.get("benchmark_identity"):
        return None
    try:
        reference, receipt = previous
        row, = [row for row in receipt["checks"] if row["id"] == required["id"]]
        if row["status"] != "pass" or row.get("benchmark_identity") != result["benchmark_identity"]:
            return None
        summary = row["summary"]["artifact"]
        old = read_json(verify_ref(ws, summary))
        if "benchmark_origin" in old:
            from plan9_verify import driver_summary
            directory = ws.path(receipt["evidence_dir"]) / required["id"]
            if row["summary"] != driver_summary(ws, required, details, row, directory, tree, go):
                raise WorkspaceError("Previous verification differs from its benchmark evidence")
            origin = old["benchmark_origin"]
        else:
            origin = {"receipt": reference, "summary": summary}
            original(ws, origin, required, details, result, tree, go)
        return origin
    except MISS as exc:
        result["bench_resume_miss"] = str(exc)
        return None


def entry(summary):
    kind, = [key for key in ("default_entry", "same_entry") if key in summary]
    return summary[kind]


def content(summary):
    receipt = entry(summary)
    return {**summary, "benchmark_origin": None,
            ("default_entry" if "default_entry" in summary else "same_entry"): {
                **receipt, "binary": receipt["binary"]["sha256"],
                "artifacts": [(Path(a["path"]).name, a["sha256"]) for a in receipt["artifacts"]]}}


def restore(ws, source, key, output, binary):
    if not source or not key:
        return None
    try:
        origin = json.loads(source)
        path = verify_ref(ws, origin["summary"])
        summary = read_json(path)
        if summary.get("sampling_identity") != key or "benchmark_origin" in summary:
            return None
        record = entry(summary)
        if record["binary"]["sha256"] != binary["sha256"]:
            return None
        # Resolve every original before writing anything; stale evidence takes the normal sampling route.
        sources = [verify_ref(ws, item) for item in record["artifacts"]]
        if any(file.parent != path.parent for file in sources) or len(set(sources)) != len(sources):
            return None
    except MISS:
        return None
    destinations = [ws.fresh_path(output / file.name) for file in sources]
    summary_path = ws.fresh_path(output / "entry-benchmark.json")
    for file, destination in zip(sources, destinations):
        shutil.copyfile(file, destination)
    record["binary"] = binary
    record["artifacts"] = [ref(ws, file) for file in destinations]
    summary["benchmark_origin"] = origin
    write_json(summary_path, summary)
    return {"status": "reused", "summary": ref(ws, summary_path), "origin": origin}
