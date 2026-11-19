#!/usr/bin/env python3
"""Schedule missing native coverage outcomes using completed per-case evidence."""

import argparse
import hashlib
import json
import platform
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_verify import strings, test_results
from plan9_assertion_reuse import native_context
from plan9_workspace import WorkspaceError, read_json, sha256_file, write_json


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def identifiers(values, name, nonempty=True):
    values = strings(values, name, nonempty=nonempty)
    if len(values) != len(set(values)):
        raise WorkspaceError("Duplicate " + name)
    return sorted(values)


GDB_TRACE = "plan9-gdb-edges-v1"


def load_cases(manifest):
    spec = read_json(manifest)
    if spec.get("schema_version") != 1:
        raise WorkspaceError("Expected a version 1 coverage plan")
    base = manifest.parent
    # Hash actual bytes, independent of temporary build and checkout paths.
    shared = {key: sha256_file(base / spec[key]) for key in ("binary", "context", "inventory")}
    if platform.system() == "Linux" and platform.machine().lower() in ("arm64", "aarch64"):
        shared["runtime"] = native_context()
        if shared["runtime"] is None:
            raise WorkspaceError("Could not establish native CPU/ISA context for coverage recovery")
    context = read_json(base / spec["context"])
    for field in ("host", "isa", "dispatch", "toolchain"):
        if not isinstance(context.get(field), str) or not context[field].strip():
            raise WorkspaceError("Missing measured coverage context: " + field)
    vl = context["vl_bytes"]
    if vl is not None and (type(vl) is not int or vl <= 0):
        raise WorkspaceError("Expected observed SVE vector length or null for a non-SVE run")
    if not isinstance(context.get("environment"), dict):
        raise WorkspaceError("Expected the effective coverage run environment")
    trace_format = spec.get("trace_format", GDB_TRACE)
    if trace_format not in (GDB_TRACE, "project-driver"):
        raise WorkspaceError("Unknown native coverage trace format")
    shared["trace_format"] = trace_format
    probe_paths = strings(spec["probes"], "probes", nonempty=trace_format != GDB_TRACE)
    shared["probes"] = [sha256_file(base / path) for path in probe_paths]
    if trace_format == GDB_TRACE:
        shared["collector"] = sha256_file(Path(__file__).with_name("plan9_gdb_edges.py"))
    scope = identifiers(read_json(base / spec["inventory"])["outcomes"], "outcomes", nonempty=False)
    cases = {}
    for case in spec["cases"]:
        name = case["id"]
        if not isinstance(name, str) or not name or name in cases:
            raise WorkspaceError("Invalid or repeated coverage case ID")
        tests = identifiers(case["tests"], "tests")
        targets = identifiers(case["targets"], "targets", nonempty=False)
        if not set(targets).issubset(scope):
            raise WorkspaceError("Coverage case targets outside the final inventory: " + name)
        # Named descriptors/fixtures also cover the invocation, oracle, seed and dispatch.
        inputs = [sha256_file(base / path) for path in strings(case["inputs"], "case inputs", nonempty=True)]
        key = digest([1, shared, name, tests, inputs, targets])
        cases[name] = {"case_key": key, "tests": tests, "targets": targets, "trace_format": trace_format}
    return scope, cases


def check_run(case, run):
    if run["case_key"] != case["case_key"]:
        raise WorkspaceError("Coverage case identity changed")
    if (run.get("trace_complete") is not True or
            any(type(run.get(k)) is not int or run[k] != 0 for k in ("inferior_exit", "native_exit"))):
        raise WorkspaceError("Coverage requires completed, passing traced and native runs")
    hits = identifiers(run["hits"], "hits", nonempty=False)
    targets = identifiers(run["attempted"], "attempted outcomes", nonempty=False)
    if not set(hits).issubset(targets) or not set(targets).issubset(case["targets"]):
        raise WorkspaceError("Unexpected coverage outcome")
    return hits


def check_gdb_trace(case, files, run):
    trace = read_json(files["trace"])
    if (trace.get("format") != GDB_TRACE or trace.get("case_key") != case["case_key"]
            or trace.get("trace_complete") is not True or type(trace.get("inferior_exit")) is not int
            or trace["inferior_exit"] != 0):
        raise WorkspaceError("Incomplete GDB edge trace or stale coverage identity")
    attempted = identifiers(trace["attempted"], "GDB attempted outcomes", nonempty=False)
    if not set(run["attempted"]).issubset(attempted):
        raise WorkspaceError("A scheduled outcome was never attempted by this GDB run")
    observed = set()
    events = trace["events"]
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise WorkspaceError("Expected a GDB event array")
    for event in events:
        if event.get("verified_step") is not True:
            continue
        origin, after, target, fallthrough = (event.get(k) for k in (
            "from_pc", "observed_pc", "target_pc", "fallthrough_pc"))
        if (any(type(pc) is not int or pc < 0 or pc % 4 for pc in (origin, after, target, fallthrough))
                or fallthrough != origin + 4 or target == fallthrough):
            continue
        side = event.get("side")
        if (side == "taken" and after == target) or (side == "fallthrough" and after == fallthrough):
            observed.add(event["outcome"])
    if not set(run["hits"]).issubset(observed):
        raise WorkspaceError("A recorded branch outcome has no verified source/successor PC in the trace")


def check_logs(case, files, run):
    if case["trace_format"] == GDB_TRACE:
        check_gdb_trace(case, files, run)
    if any(files[k].samefile(files["native_recheck"]) for k in ("trace", "traced_tests")):
        raise WorkspaceError("Supply a separate untraced assertion run")
    if any(not test_results(files[name], case["tests"])[1] for name in ("traced_tests", "native_recheck")):
        raise WorkspaceError("A named test or package did not pass")


LOGS = ("trace", "traced_tests", "native_recheck")


def archive_run(store, cases, observation):
    run = read_json(observation)
    case = cases[run["case"]]
    check_run(case, run)
    files = {k: (observation.parent / run[k]).resolve(strict=True) for k in LOGS}
    check_logs(case, files, run)
    fields = ("case", "case_key", "trace_complete", "inferior_exit", "native_exit", "attempted", "hits")
    receipt = {k: run[k] for k in fields}
    receipt["files"] = {}
    for kind, path in files.items():
        if not path.stat().st_size:
            raise WorkspaceError("Empty coverage evidence: " + kind)
        receipt["files"][kind] = {"path": path.relative_to(store).as_posix(), "sha256": sha256_file(path)}
    dest = store / case["case_key"] / (digest(receipt) + ".json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_json(dest, receipt)
    except FileExistsError:
        if read_json(dest) != receipt:
            raise WorkspaceError("Coverage checkpoint differs at " + str(dest))
    return {"checkpoint": str(dest)}


def missing_plan(store, scope, cases):
    witnesses, ignored, found = [], [], set()
    attempted = {name: set() for name in cases}
    for name, case in cases.items():
        for path in sorted((store / case["case_key"]).glob("*.json")):
            try:
                run = read_json(path)
                if path.stem != digest(run) or run["case"] != name:
                    raise WorkspaceError("Checkpoint identity mismatch")
                hits = check_run(case, run)
                files = {}
                for kind in LOGS:
                    ref = run["files"][kind]
                    item = (store / ref["path"]).resolve(strict=True)
                    item.relative_to(store)
                    if sha256_file(item) != ref["sha256"]:
                        raise WorkspaceError("Changed coverage evidence: " + kind)
                    files[kind] = item
                check_logs(case, files, run)
            except (ValueError, TypeError, OSError, KeyError) as exc:
                ignored.append({"checkpoint": str(path), "reason": str(exc)})
                continue
            found.update(hits)
            attempted[name].update(run["attempted"])
            witnesses.append({"case": name, "checkpoint": str(path), "hits": hits})
    remaining = set(scope) - found
    runs = []
    for name, case in cases.items():
        targets = sorted(remaining.intersection(case["targets"]) - attempted[name])
        if targets:
            runs.append({"case": name, "case_key": case["case_key"], "targets": targets})
    runs.sort(key=lambda row: (-len(row["targets"]), row["case"]))
    needs_case = remaining.difference(target for row in runs for target in row["targets"])
    return {"missing": sorted(remaining), "needs_new_case": sorted(needs_case), "cases": runs,
            "witnesses": witnesses, "ignored": ignored}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--record", type=Path, help="Archive the driver's completed observation")
    args = parser.parse_args()
    try:
        store = args.store.resolve()
        scope, cases = load_cases(args.manifest)
        result = archive_run(store, cases, args.record) if args.record else missing_plan(store, scope, cases)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, TypeError, OSError, KeyError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
