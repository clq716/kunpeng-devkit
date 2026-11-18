#!/usr/bin/env python3
"""Run stage-5 checks on an isolated Plan 9 delivery tree and archive the results."""

import argparse
import json
import math
import os
import platform
import re
import shlex
import shutil
import signal
from statistics import median
import subprocess
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_resources import asm_symbol_name as symbol_name
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


BUILD_KINDS = {"amd64_build": "amd64", "arm64_build": "arm64", "asmdecl": "arm64"}
TEST_KINDS = {"differential", "dispatch", "fallback", "specialty"}
DRIVER_KINDS = {"coverage", "performance"}
CHECK_KINDS = set(BUILD_KINDS) | TEST_KINDS | DRIVER_KINDS
CHECK_ORDER = {**dict.fromkeys(BUILD_KINDS, 0), **dict.fromkeys(TEST_KINDS, 1), "coverage": 2, "performance": 3}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def strings(values, field, nonempty=False):
    if (not isinstance(values, list) or (nonempty and not values)
            or any(not isinstance(value, str) or not value or "\0" in value for value in values)):
        raise WorkspaceError("Expected an array of strings for " + field)
    return values


def required_checks(proposal):
    if proposal.get("schema_version") != 1 or not isinstance(proposal.get("required_checks"), list):
        raise WorkspaceError("Expected a version 1 proposal with required_checks")
    checks = {}
    for check in proposal["required_checks"]:
        name, kind = check["id"], check["kind"]
        if not ID.fullmatch(name) or name in checks or kind not in CHECK_KINDS:
            raise WorkspaceError("Invalid or repeated required check: " + name)
        if kind in TEST_KINDS:
            tests = strings(check.get("tests"), name + ".tests", nonempty=True)
            if any(not test.startswith("Test") for test in tests) or len(set(tests)) != len(tests):
                raise WorkspaceError("Expected distinct Go test names for " + name)
        checks[name] = check
    if not checks:
        raise WorkspaceError("The proposal must require verification")
    return checks


def relative_path(value):
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise WorkspaceError("Expected a relative path within the verification directory: " + str(value))
    return path


def local_path(directory, value):
    path = directory / relative_path(value)
    if path.resolve() != path:
        raise WorkspaceError("Verification paths cannot traverse symbolic links: " + str(path))
    return path


def load_spec(spec, checks, summary_version=None):
    if spec.get("schema_version") != 1 or not isinstance(spec.get("checks"), dict):
        raise WorkspaceError("Expected a version 1 verification spec with a checks object")
    if set(spec["checks"]) != set(checks):
        raise WorkspaceError("Verification spec checks must match the proposal")
    if not Path(spec["go"]["path"]).is_absolute():
        raise WorkspaceError("Use the project's locked absolute Go executable path")
    if not isinstance(spec.get("overlays", []), list):
        raise WorkspaceError("Expected an overlays array")
    for name, required in checks.items():
        details = spec["checks"][name]
        kind = required["kind"]
        if type(details.get("timeout_seconds", 600)) is not int or details.get("timeout_seconds", 600) <= 0:
            raise WorkspaceError("Expected a positive timeout_seconds for " + name)
        relative_path(details.get("cwd", "."))
        if not isinstance(details.get("inputs", []), list):
            raise WorkspaceError("Expected an inputs array for " + name)
        if kind in BUILD_KINDS:
            strings(details.get("args"), name + ".args", nonempty=True)
            if "output" in details and (kind == "asmdecl" or relative_path(details["output"]) == Path(".")):
                raise WorkspaceError("Expected a build output name relative to the evidence directory: " + name)
            continue
        package = details.get("package")
        if not isinstance(package, str) or not package or package.startswith("-") or "..." in package:
            raise WorkspaceError("Select a single Go test package for " + name)
        flags = strings(details.get("build_args", []), name + ".build_args")
        if any(flag.partition("=")[0] in ("-c", "-args", "--", "-o", "-n") for flag in flags):
            raise WorkspaceError("Build flags must preserve the locked test output for " + name)
        if kind in TEST_KINDS:
            strings(details.get("test_args", []), name + ".test_args")
            continue
        argv = strings(details.get("argv"), name + ".argv", nonempty=True)
        if not Path(argv[0]).is_absolute() or not {"@BINARY@", "@EVIDENCE_DIR@"}.issubset(argv):
            raise WorkspaceError("A verification driver must use an absolute executable, @BINARY@ and @EVIDENCE_DIR@")
        artifacts = strings(details.get("artifacts"), name + ".artifacts", nonempty=True)
        if len(set(artifacts)) != len(artifacts) or any(relative_path(item) == Path(".") for item in artifacts):
            raise WorkspaceError("Expected distinct artifact paths for " + name)
        if summary_version == 1 and details.get("summary") not in artifacts:
            raise WorkspaceError("Declare a structured summary artifact for " + name)
        if not details.get("inputs"):
            raise WorkspaceError("Record the driver inputs for " + name)
    return spec


def ensure_tree(ws, checkout, tree, overlays):
    if ws.index_tree(checkout) != tree or ws.git_bytes("diff", "--no-ext-diff", "--name-only", "-z", "--", cwd=checkout):
        raise WorkspaceError("Verification changed the production source tree")
    actual = ws.git_bytes("ls-files", "--others", "-z", cwd=checkout).split(b"\0")[:-1]
    if set(map(os.fsdecode, actual)) != set(overlays):
        raise WorkspaceError("Verification checkout contains unexpected files")
    for target, expected in overlays.items():
        if sha256_file(local_path(checkout, target)) != expected:
            raise WorkspaceError("Verification changed the test overlay: " + target)


def add_overlays(ws, checkout, spec):
    expected = {}
    for overlay in spec.get("overlays", []):
        destination = local_path(checkout, overlay["target"])
        target = destination.relative_to(checkout)
        if (not (destination.name.endswith("_test.go") or "testdata" in target.parts[:-1])
                or destination.exists()):
            raise WorkspaceError("Overlays must add new *_test.go or testdata files: " + overlay["target"])
        source = verify_ref(ws, overlay["source"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        expected[target.as_posix()] = overlay["source"]["sha256"]
    return expected


def verify_inputs(ws, checkout, proposal, spec):
    for detail in spec["checks"].values():
        for artifact in detail.get("inputs", []):
            verify_ref(ws, artifact)
    installed = {relative_path(item["target"]).as_posix(): item["source"] for item in spec.get("overlays", [])}
    for artifact in installed.values():
        verify_ref(ws, artifact)
    for candidate in proposal.get("candidates", []):
        scoped = [item["id"] for item in proposal["required_checks"]
                  if (item.get("candidate_id"), item.get("revision")) == (candidate["candidate_id"], candidate["revision"])]
        declared = list(installed.values())
        for check in scoped:
            declared.extend(spec["checks"][check].get("inputs", []))
        for frozen in candidate.get("validation_inputs", []):
            archived = frozen["archived"]
            verify_ref(ws, archived)
            if frozen.get("target"):
                target = local_path(checkout, frozen["target"])
                matches = target.is_file() and sha256_file(target) == archived["sha256"]
            else:
                matches = any(item["path"] in (archived["path"], frozen["source_path"])
                              and item["sha256"] == archived["sha256"] for item in declared)
            if not matches:
                raise WorkspaceError("Frozen verification input missing or changed: " + frozen["source_path"])


def arm64_binary(path):
    with path.open("rb") as stream:
        header = stream.read(20)
    return len(header) == 20 and header[:6] == b"\x7fELF\x02\x01" and header[18:] == b"\xb7\0"


def test_results(log, tests):
    # The package can succeed while an individual requested test was skipped or absent.
    seen = set()
    outcomes = {}
    package_outcome = None
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                name, action = event.get("Test"), event.get("Action")
                if name in tests:
                    if action == "run":
                        seen.add(name)
                    elif action in ("pass", "skip", "fail"):
                        if outcomes.get(name) not in ("fail", "skip"):
                            outcomes[name] = action
                elif not name and action in ("pass", "skip", "fail"):
                    package_outcome = action
    results = {name: outcomes.get(name, "missing") if name in seen else "missing" for name in tests}
    return results, package_outcome == "pass" and all(result == "pass" for result in results.values())


def scope_key(item):
    path, symbol, variant = (item.get(key) for key in ("path", "symbol", "variant"))
    if any(not isinstance(value, str) or not value.strip() for value in (path, symbol, variant)):
        raise WorkspaceError("Coverage scope requires path, symbol and variant")
    if relative_path(path).as_posix() != path or not path.endswith(".s"):
        raise WorkspaceError("Coverage scope must identify an assembly source path: " + path)
    return path, symbol_name(symbol), variant


def check_coverage_scope(ws, proposal, checks, checkout):
    if proposal.get("driver_summary_version") != 1:
        return
    from plan9_resources import symbol_text

    scopes = {}
    for item in checks.values():
        if item["kind"] != "coverage":
            continue
        scope = item.get("scope")
        if not isinstance(scope, list) or not scope:
            raise WorkspaceError("Coverage requires the final assembly scope for " + item["id"])
        keys = [scope_key(target) for target in scope]
        if len(set(keys)) != len(keys):
            raise WorkspaceError("Repeated coverage scope entry for " + item["id"])
        for target in scope:
            symbol_text(local_path(checkout, target["path"]).read_text(encoding="utf-8"), target["symbol"])
        key = (item.get("candidate_id"), item.get("revision"))
        scopes.setdefault(key, set()).update((path, symbol) for path, symbol, _ in keys)
    usage = proposal.get("resource_usage", {})
    if "implementation_coverage" in usage:
        placements = [placement for function in usage["implementation_coverage"]
                      for placement in function["targets"]
                      if placement["candidate_id"] is not None or function["status"] == "complete"]
    else:
        placements = [{**record, "candidate_id": row["candidate_id"], "revision": row["revision"]}
                      for row in usage.get("candidates", []) if row["status"] == "selected"
                      for record in row["actual_use"] + row["model_work"]]
    for item in placements:
        target = item.get("target")
        if target and target["file"].endswith(".s") and target.get("kind") != "data":
            key = item["candidate_id"], item["revision"]
            if (target["file"], symbol_name(target["symbol"])) not in scopes.get(key, set()):
                raise WorkspaceError("Coverage scope omits a delivered assembly symbol: " + target["symbol"])



def coverage_summary(summary, required, evidence):
    functions = summary["functions"]
    expected = {scope_key(item) for item in required["scope"]}
    if not isinstance(functions, list) or len(functions) != len(expected):
        raise WorkspaceError("Coverage summary must account for each declared implementation")
    observed = set()
    for item in functions:
        key = scope_key(item)
        observed.add(key)
        reachable = strings(item.get("reachable"), "reachable branch outcomes")
        hit = strings(item.get("hit"), "hit branch outcomes")
        if len(set(reachable)) != len(reachable) or len(set(hit)) != len(hit) or set(reachable) != set(hit):
            raise WorkspaceError("Coverage does not account for all reachable branch outcomes: " + key[1])
        if item.get("unknown") != [] or item.get("functional") != "pass":
            raise WorkspaceError("Coverage contains unknown outcomes or incomplete functional checks: " + key[1])
        if item.get("branch_status") != ("pass" if reachable else "no_branches"):
            raise WorkspaceError("Coverage branch status disagrees with the denominator: " + key[1])
        trace = evidence(item["trace"])
        plain = evidence(item["native_recheck"])
        tests = strings(item.get("tests"), "untraced assertion tests", nonempty=True)
        if trace == plain or not test_results(plain, tests)[1]:
            raise WorkspaceError("Coverage requires a separate passing untraced assertion run: " + key[1])
    if observed != expected:
        raise WorkspaceError("Coverage summary does not match the declared final assembly scope")
    return {"variants": len(observed), "branch_outcomes": sum(len(item["hit"]) for item in functions)}


def benchmark_samples(path, name, *, only=False):
    samples = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if not parts or parts[0] != name:
            if only and parts and parts[0].startswith("Benchmark"):
                raise WorkspaceError("Unexpected benchmark in same-entry samples: " + parts[0])
            continue
        if len(parts) < 4 or not parts[1].isdigit() or int(parts[1]) <= 0 or len(parts) % 2:
            raise WorkspaceError("Malformed benchmark sample: " + line)
        metrics = dict(zip(parts[3::2], parts[2::2]))
        value = float(metrics["ns/op"])
        if not math.isfinite(value) or value < 0:
            raise WorkspaceError("Invalid benchmark duration: " + line)
        samples.append(value)
    if not samples:
        raise WorkspaceError("Missing raw benchmark samples for " + name)
    return samples


def benchmark_comparison(path, name, baseline_count, candidate_count):
    row = re.compile(r"\s*(\S+)\s+.+\s+(~|[+-]?[0-9.]+%)\s+\(p=([0-9.]+) n=(\d+)(?:\+(\d+))?\)")
    matches = []
    timing = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if "vs base" in line and line.lstrip().startswith(("│", "|")):
            timing = bool(re.search(r"\b(?:sec|ns)/op\b", line))
        match = row.match(line)
        if timing and match and match[1] == name.removeprefix("Benchmark"):
            matches.append(match)
    if len(matches) != 1:
        raise WorkspaceError("Expected one benchstat timing comparison for " + name)
    match = matches[0]
    p = float(match[3])
    if not 0 <= p <= 1 or (int(match[4]), int(match[5] or match[4])) != (baseline_count, candidate_count):
        raise WorkspaceError("Benchstat evidence does not match the sample counts for " + name)
    return p, match[2] != "~"


def performance_summary(summary, evidence):
    measurements = summary["measurements"]
    if not isinstance(measurements, list) or not measurements:
        raise WorkspaceError("Performance summary requires actual entry measurements")
    results, seen = [], set()
    for item in measurements:
        entry, name, conditions = (item.get(key) for key in ("entry", "benchmark", "conditions"))
        if (any(not isinstance(value, str) or not value.strip() for value in (entry, name, conditions))
                or not name.startswith("Benchmark") or any(char.isspace() for char in name)):
            raise WorkspaceError("Performance requires the actual entry, raw benchmark name and measurement conditions")
        if item.get("untraced") is not True:
            raise WorkspaceError("Performance samples must come from execution without tracing")
        baseline = item["baseline"]
        mode = baseline["kind"]
        identity = (entry, name, mode, conditions)
        if identity in seen:
            raise WorkspaceError("Repeated performance measurement for " + name)
        seen.add(identity)
        candidate_path = evidence(item["candidate_samples"])
        sampled = benchmark_samples(candidate_path, name)
        row = {"entry": entry, "benchmark": name, "baseline": mode, "conditions": conditions,
               "candidate_samples": len(sampled), "candidate_ns_per_op": median(sampled)}
        if mode == "absolute":
            if not isinstance(baseline.get("reason"), str) or not baseline["reason"].strip():
                raise WorkspaceError("Record why this measurement has no comparison baseline")
            if "benchstat" in item or "samples" in baseline:
                raise WorkspaceError("Absolute measurements must only report candidate samples")
            row["reason"] = baseline["reason"]
        elif mode in {"original_arm64", "arm64_scalar", "same_entry"}:
            if mode == "same_entry" and "same_entry" not in summary:
                raise WorkspaceError("Same-entry samples require a structured comparison receipt")
            if not isinstance(baseline.get("identity"), str) or not baseline["identity"].strip():
                raise WorkspaceError("Record the measured arm64 baseline identity")
            before = evidence(baseline["samples"])
            benchstat = item["benchstat"]
            statistics = evidence(benchstat["artifact"])
            if len({before, candidate_path, statistics}) != 3:
                raise WorkspaceError("The comparison requires separate baseline, candidate and benchstat artifacts")
            compared = benchmark_samples(before, name)
            if min(len(compared), len(sampled)) < 10:
                raise WorkspaceError("Plan 9 comparison requires at least ten samples per version: " + name)
            alpha, version = benchstat.get("alpha", 0.05), benchstat.get("version")
            if (type(alpha) not in (int, float) or not 0 < alpha < 1
                    or not isinstance(version, str) or not version.strip()):
                raise WorkspaceError("Record benchstat version and significance level for " + name)
            p, significant = benchmark_comparison(statistics, name, len(compared), len(sampled))
            # Benchstat prints rounded p-values. Its comparison marker retains the actual decision.
            if (significant and p > alpha + 0.0005) or (not significant and p < alpha - 0.0005):
                raise WorkspaceError("Benchstat comparison disagrees with the declared significance level: " + name)
            old, new = median(compared), median(sampled)
            row.update(baseline_identity=baseline["identity"], baseline_samples=len(compared),
                       baseline_ns_per_op=old, time_reduction=(old - new) / old if old else None,
                       p=p, alpha=alpha, significant=significant, benchstat_version=version)
        else:
            raise WorkspaceError("Unknown performance baseline kind: " + str(mode))
        results.append(row)
    return {"measurements": results}


ENTRY_MODES = ("baseline", "candidate")
ENTRY_EVENT = "PLAN9_ENTRY "


def entry_spec(workspace, reference):
    spec = read_json(verify_ref(workspace, reference))
    if (spec.get("schema_version") != 1
            or type(spec.get("revision")) is not int or spec["revision"] < 1
            or any(not isinstance(spec.get(key), str) or not spec[key].strip()
                   for key in ("check_id", "candidate_id", "result_tree", "entry", "function_id"))
            or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", spec.get("switch_env", ""))):
        raise WorkspaceError("Invalid same-entry comparison identity")
    workloads = spec["workloads"]
    if not isinstance(workloads, list) or not workloads:
        raise WorkspaceError("Freeze at least one workload for same-entry comparison")
    names = set()
    compares_routes = False
    for workload in workloads:
        name = workload["id"]
        if (not isinstance(name, str) or not ID.fullmatch(name) or name in names
                or type(workload["work_per_op"]) is not int or workload["work_per_op"] <= 0
                or any(not isinstance(workload[key], str) or not workload[key].strip()
                       for key in ("unit", "conditions", "selector", "benchmark"))
                or not re.fullmatch(r"Benchmark\S+", workload["benchmark"])):
            raise WorkspaceError("Invalid or repeated frozen workload: " + name)
        names.add(name)
        verify_ref(workspace, workload["input"])
        modes = workload["modes"]
        if set(modes) != set(ENTRY_MODES):
            raise WorkspaceError("Each workload needs baseline and candidate modes")
        for mode in modes.values():
            if (not isinstance(mode["value"], str) or "\0" in mode["value"]
                    or not isinstance(mode["route"], str) or not mode["route"].strip()
                    or not isinstance(mode["test"], str) or not re.fullmatch(r"Test\w+(?:/[^\s/]+)*", mode["test"])):
                raise WorkspaceError("Each mode needs its selector value, expected route and named Go test")
        if modes["baseline"]["value"] == modes["candidate"]["value"]:
            raise WorkspaceError("A same-entry comparison needs two distinct selector settings")
        compares_routes |= modes["baseline"]["route"] != modes["candidate"]["route"]
    if not compares_routes:
        raise WorkspaceError("At least one workload must exercise different dispatched paths")
    return spec


def activation_event(path, spec, workload, mode):
    name = mode["test"]
    if not test_results(path, [name])[1]:
        raise WorkspaceError("Required activation test did not pass: " + name)
    expected = {"entry": spec["entry"], "workload": workload["id"],
                "input_sha256": workload["input"]["sha256"], "unit": workload["unit"],
                "work_per_op": workload["work_per_op"], "route": mode["route"]}
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("Test") == name:
            message = item.get("Output", "").strip()
            if message.startswith(ENTRY_EVENT):
                events.append(json.loads(message[len(ENTRY_EVENT):]))
    if (len(events) != 1 or not isinstance(events[0], dict)
            or any(events[0].get(field) != value for field, value in expected.items())
            or type(events[0].get("calls")) is not int or events[0]["calls"] <= 0):
        raise WorkspaceError("Activation evidence does not match the frozen entry, workload and route: " + name)
    return events[0]


def checked_same_entry(workspace, summary, evidence, *, binary=None, result_tree=None, go_sha256=None, expected=None):
    receipt = summary["same_entry"]
    spec = entry_spec(workspace, receipt["spec"])
    keys = ("check_id", "candidate_id", "revision", "result_tree", "entry", "function_id", "region_id", "template_id")
    if any(summary.get(key) != spec.get(key) for key in keys):
        raise WorkspaceError("Same-entry receipt differs from its frozen comparison spec")
    if result_tree is not None and spec["result_tree"] != result_tree:
        raise WorkspaceError("Same-entry comparison used a different source tree")
    if expected and any(spec.get(key) != value for key, value in expected.items()):
        raise WorkspaceError("Same-entry comparison does not match the regional plan")
    recorded_binary = receipt["binary"]
    binary_path = verify_ref(workspace, recorded_binary)
    if (not arm64_binary(binary_path) or recorded_binary["sha256"] != summary["binary_sha256"]
            or (binary is not None and recorded_binary != binary)):
        raise WorkspaceError("Same-entry comparison used a different or non-arm64 binary")
    if (any(not re.fullmatch(r"[0-9a-f]{64}", receipt.get(key, "")) for key in ("go_sha256", "benchstat_sha256"))
            or (go_sha256 is not None and receipt["go_sha256"] != go_sha256)):
        raise WorkspaceError("Same-entry comparison does not match the pinned Go and benchstat tools")
    if (receipt["host"].get("system") != "Linux" or receipt["host"].get("machine") not in ("aarch64", "arm64")
            or not receipt["host"].get("node") or not receipt["host"].get("release")):
        raise WorkspaceError("Same-entry comparison requires a native Linux/arm64 host identity")
    measurements = summary["measurements"]
    runs = receipt["workloads"]
    if len(spec["workloads"]) != len(measurements) or len(measurements) != len(runs):
        raise WorkspaceError("Missing same-entry workload measurements")
    parsed = []
    for workload, measured, run in zip(spec["workloads"], measurements, runs):
        modes = workload["modes"]
        name = workload["benchmark"]
        if (run["id"] != workload["id"] or measured["entry"] != spec["entry"]
                or measured["conditions"] != workload["conditions"] or measured["benchmark"] != name
                or measured["baseline"]["kind"] != "same_entry"
                or measured["baseline"]["identity"] != modes["baseline"]["route"]):
            raise WorkspaceError("Same-entry measurement differs from its frozen workload: " + workload["id"])
        activations = run["activation"]
        if set(activations) != set(ENTRY_MODES):
            raise WorkspaceError("Missing named activation for " + workload["id"])
        for label in ENTRY_MODES:
            activation_event(evidence(activations[label]), spec, workload, modes[label])
        count = len(run["rounds"])
        if count < 20 or count % 2:
            raise WorkspaceError("Each mode requires at least ten independent sample processes")
        artifacts = set(activations.values())
        groups = {label: [] for label in ENTRY_MODES}
        for number, sample in enumerate(run["rounds"]):
            order = ENTRY_MODES if (number // 2) % 2 == 0 else ENTRY_MODES[::-1]
            label = order[number % 2]
            if sample["round"] != number // 2 + 1 or sample["mode"] != label or sample["artifact"] in artifacts:
                raise WorkspaceError("Same-entry sample processes are not distinct and interleaved")
            artifacts.add(sample["artifact"])
            values = benchmark_samples(evidence(sample["artifact"]), name, only=True)
            if len(values) != 1 or values[0] <= 0:
                raise WorkspaceError("Expected exactly one positive timing per process")
            groups[label].extend(values)
        for label, filename in (("baseline", measured["baseline"]["samples"]),
                                ("candidate", measured["candidate_samples"])):
            if benchmark_samples(evidence(filename), name, only=True) != groups[label]:
                raise WorkspaceError("Combined samples differ from their per-process evidence")
        parsed.append({"id": workload["id"], "input": workload["input"], "unit": workload["unit"],
                       "work_per_op": workload["work_per_op"],
                       "routes": {label: modes[label]["route"] for label in ENTRY_MODES},
                       "tests": {label: modes[label]["test"] for label in ENTRY_MODES}})
    return {"spec": receipt["spec"], "binary": recorded_binary, "workloads": parsed}


def check_regional_dispatch(checked, tests=None):
    workloads = checked["workloads"]
    observed = {name for item in workloads for name in item["tests"].values()}
    if tests is not None and not observed <= set(tests):
        raise WorkspaceError("Regional performance used an unfrozen activation test")
    if not any(item["routes"]["candidate"] == "sve" and item["routes"]["baseline"] != "sve"
               for item in workloads):
        raise WorkspaceError("Regional performance must show the actual SVE path against a non-SVE control")


def validate_regional_measurement(workspace, evidence_ref, archive, entry):
    """Validate same-entry evidence retained for a regional candidate outside the final delivery."""
    path = verify_ref(workspace, evidence_ref)
    summary = read_json(path)
    if summary.get("schema_version") != 1 or summary.get("kind") != "performance":
        raise WorkspaceError("Expected a version 1 same-entry performance receipt")
    receipt = summary.get("same_entry")
    if not isinstance(receipt, dict):
        raise WorkspaceError("Regional performance requires a same-entry comparison receipt")
    refs = {item["path"]: item for item in receipt["artifacts"]}
    if len(refs) != len(receipt["artifacts"]):
        raise WorkspaceError("Repeated regional performance artifact reference")

    def evidence(name):
        key = workspace.relative(local_path(path.parent, name))
        if key not in refs:
            raise WorkspaceError("Missing regional performance artifact: " + name)
        return verify_ref(workspace, refs[key])

    expected = {key: archive[key] for key in ("candidate_id", "revision", "result_tree")}
    expected.update({key: entry[key] for key in ("entry", "function_id", "region_id", "template_id")
                     if key in entry})
    checked = checked_same_entry(workspace, summary, evidence, expected=expected,
                                 go_sha256=archive["toolchain"]["binary_sha256"])
    frozen = {item["archived"]["sha256"] for item in archive["validation_inputs"]}
    if any(workload["input"]["sha256"] not in frozen for workload in checked["workloads"]):
        raise WorkspaceError("Regional performance did not use frozen candidate inputs")
    integration = entry.get("integration")
    check_regional_dispatch(checked, integration["dispatch_tests"] if integration is not None else None)
    return {**performance_summary(summary, evidence), "same_entry": checked}


def driver_summary(ws, required, details, result, directory, result_tree=None, go_sha256=None):
    declared = {item["path"]: item for item in result["artifacts"]}

    def evidence(name):
        path = local_path(directory, name)
        artifact = declared.get(ws.relative(path))
        if artifact is None:
            raise WorkspaceError("Summary evidence is not a declared check artifact: " + name)
        return verify_ref(ws, artifact)

    path = evidence(details["summary"])
    summary = read_json(path)
    identity = {"schema_version": 1, "kind": required["kind"], "check_id": required["id"],
                "candidate_id": required.get("candidate_id"), "revision": required.get("revision"),
                "binary_sha256": result["binary"]["sha256"]}
    if any(summary.get(key) != value for key, value in identity.items()):
        raise WorkspaceError("Driver summary belongs to a different check, candidate or binary")
    regional = required.get("regional_sve") if required["kind"] == "performance" else None
    if regional is not None and "same_entry" not in summary:
        raise WorkspaceError("Regional SVE performance requires a same-entry comparison receipt")
    checked = (coverage_summary(summary, required, evidence) if required["kind"] == "coverage"
               else performance_summary(summary, evidence))
    if required["kind"] == "performance" and "same_entry" in summary:
        expected = {key: regional[key] for key in ("entry", "function_id", "region_id", "template_id")
                    if key in regional} if regional is not None else None
        checked["same_entry"] = checked_same_entry(
            ws, summary, evidence, binary=result["binary"], result_tree=result_tree, go_sha256=go_sha256,
            expected=expected,
        )
        frozen = {item["sha256"] for item in details["inputs"]}
        if checked["same_entry"]["spec"]["sha256"] not in frozen or any(
                row["input"]["sha256"] not in frozen for row in checked["same_entry"]["workloads"]):
            raise WorkspaceError("Same-entry comparison spec and inputs must be part of the verification inputs")
        if regional is not None:
            check_regional_dispatch(checked["same_entry"], regional["dispatch_tests"])
    return {"artifact": ref(ws, path), **checked}


def run_command(argv, cwd, env, log, timeout):
    with log.open("xb") as stream:
        try:
            with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                  stderr=subprocess.STDOUT, start_new_session=True) as process:
                try:
                    return process.wait(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    stream.write(b"\nVerification command interrupted or timed out\n")
                    if isinstance(exc, KeyboardInterrupt):
                        raise
                    return 124
        except OSError as exc:
            stream.write((str(exc) + "\n").encode("utf-8", errors="replace"))
            return 126


def build_env(ws, spec, details, arch, cache):
    changes = {**spec.get("env", {}), **details.get("env", {})}
    if any(not isinstance(value, str) or "\0" in value or key.startswith("GIT_") for key, value in changes.items()):
        raise WorkspaceError("Expected explicit string build environment settings")
    for key, fallback in (("GOCACHE", "cache"), ("GOTMPDIR", "tmp"), ("GOMODCACHE", "modules")):
        directory = ws.path(changes.get(key, cache / fallback))
        if directory == ws.repo or ws.repo in directory.parents:
            raise WorkspaceError("Keep build caches outside the candidate repository")
        directory.mkdir(parents=True, exist_ok=True)
        changes[key] = str(directory)
    changes.update(GOOS="linux", GOARCH=arch, GOTOOLCHAIN="local")
    return changes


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


def verify_go_environment(ws, checkout, cwd, details, effective, arch):
    if effective.get("GOOS") != "linux" or effective.get("GOARCH") != arch:
        raise WorkspaceError("Go verification target differs from the required architecture")
    for key in ("GOWORK", "GOMOD"):
        if effective.get(key) not in (None, "", "off", os.devnull):
            tracked_config(ws, checkout, cwd, effective[key])
    verify_go_flags(ws, checkout, cwd, shlex.split(effective.get("GOFLAGS", "")))
    verify_go_flags(ws, checkout, cwd, details.get("args", details.get("build_args", [])))


def locked_toolchains(ws, proposal, spec):
    toolchains = []
    for candidate in proposal.get("candidates", []):
        recipe = read_json(verify_ref(ws, candidate["replay"]))
        identity = recipe["toolchain"]
        if identity["binary_sha256"] != spec["go"]["sha256"]:
            raise WorkspaceError("Verification Go must match the recorded candidate toolchain")
        toolchains.append(identity)
    return toolchains


def run_check(ws, required, details, spec, checkout, evidence, cache, ensure_source, toolchains,
              summary_version=None, result_tree=None):
    name, kind = required["id"], required["kind"]
    directory = evidence / name
    directory.mkdir()
    log = directory / "run.log"
    cwd = local_path(checkout, details.get("cwd", "."))
    arch = BUILD_KINDS.get(kind, "arm64")
    change_env = build_env(ws, spec, details, arch, cache)
    env = {**ws.env, **change_env}
    go = spec["go"]["path"]
    timeout = details.get("timeout_seconds", 600)
    result = {"id": name, "kind": kind, "cwd": ws.relative(cwd), "env": change_env}
    ensure_source()
    if kind in BUILD_KINDS:
        if kind == "asmdecl":
            argv = [go, "vet", "-asmdecl"]
        else:
            argv = [go, "build"]
            output = os.devnull
            if "output" in details:
                destination = local_path(directory, details["output"])
                as_directory = details["output"].endswith("/")
                (destination if as_directory else destination.parent).mkdir(parents=True, exist_ok=True)
                output = str(destination) + (os.sep if as_directory else "")
            argv.extend(("-o", output))
        argv.extend(details["args"])
    elif sys.platform != "linux" or platform.machine().lower() not in ("aarch64", "arm64"):
        log.write_text("This check requires native Linux arm64 execution.\n", encoding="utf-8")
        result.update(status="blocked", exit_code=None, log=ref(ws, log))
        return result

    env_log = directory / "go-env.json"
    env_argv = [go, "env", "-json", "GOFLAGS", "GOWORK", "GOMOD", "GOTOOLDIR", "GOVERSION", "GOOS", "GOARCH"]
    code = run_command(env_argv, cwd, env, env_log, timeout)
    result["go_env"] = ref(ws, env_log)
    if code != 0:
        log.write_text("Could not read the effective Go configuration.\n", encoding="utf-8")
        result.update(status="fail", exit_code=code, log=ref(ws, log))
        return result
    effective = read_json(env_log)
    verify_go_environment(ws, checkout, cwd, details, effective, arch)
    assembler_hash = sha256_file(Path(effective["GOTOOLDIR"]) / "asm")
    if any(assembler_hash != identity["assembler_sha256"] for identity in toolchains):
        raise WorkspaceError("Verification assembler differs from the candidate toolchain")
    result["assembler_sha256"] = assembler_hash
    ensure_source()
    if kind in BUILD_KINDS:
        result.update(argv=argv, exit_code=run_command(argv, cwd, env, log, timeout))
        result.update(status="pass" if result["exit_code"] == 0 else "fail", log=ref(ws, log))
        return result

    binary = directory / "project.test"
    build_log = directory / "build.log"
    build = [go, "test", "-c", "-o", str(binary), *details.get("build_args", []), details["package"]]
    code = run_command(build, cwd, env, build_log, timeout)
    result.update(build_argv=build, build_exit_code=code, build_log=ref(ws, build_log))
    if code != 0 or not binary.is_file() or not arm64_binary(binary):
        log.write_text("A native arm64 test executable was not produced.\n", encoding="utf-8")
        result.update(status="fail", exit_code=None, log=ref(ws, log))
        return result

    result["binary"] = ref(ws, binary)
    ensure_source()
    if kind in TEST_KINDS:
        argv = [go, "tool", "test2json", "-p", details["package"], str(binary), "-test.v", *details.get("test_args", [])]
    else:
        substitutions = {"@BINARY@": str(binary), "@EVIDENCE_DIR@": str(directory)}
        argv = [substitutions.get(value, value) for value in details["argv"]]
    code = run_command(argv, cwd, env, log, timeout)
    result.update(argv=argv, exit_code=code, log=ref(ws, log))
    passed = code == 0
    if kind in TEST_KINDS:
        result["tests"], completed = test_results(log, required["tests"])
        passed = passed and completed
    else:
        artifacts = [local_path(directory, value) for value in details["artifacts"]]
        available = [path for path in artifacts if path.is_file() and path.stat().st_size]
        result["artifacts"] = [ref(ws, path) for path in available]
        passed = passed and len(available) == len(artifacts)
        if summary_version == 1 and passed:
            try:
                result["summary"] = driver_summary(ws, required, details, result, directory, result_tree,
                                                   spec["go"]["sha256"])
            except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
                result["summary_error"] = str(exc)
                passed = False
    verify_ref(ws, result["binary"])
    result["status"] = "pass" if passed else "fail"
    return result


def blocked_check(ws, evidence, required, reason):
    path = evidence / (required["id"] + ".blocked.log")
    path.write_text(reason + "\n", encoding="utf-8")
    return {"id": required["id"], "kind": required["kind"], "status": "blocked", "exit_code": None,
            "log": ref(ws, path)}


def verify(ws, proposal_path, spec_path, output):
    proposal_path, spec_path = ws.path(proposal_path), ws.path(spec_path)
    output = ws.fresh_path(output)
    if output == ws.repo or ws.repo in output.parents:
        raise WorkspaceError("Keep verification receipts outside the candidate repository")
    proposal = read_json(proposal_path)
    checks = required_checks(proposal)
    summary_version = proposal.get("driver_summary_version")
    tree = ws.tree(proposal["result_tree"])
    ws.commit(proposal["base_commit"])
    spec = load_spec(read_json(spec_path), checks, summary_version)
    if sha256_file(spec["go"]["path"]) != spec["go"]["sha256"]:
        raise WorkspaceError("Locked Go executable digest does not match the verification spec")
    toolchains = locked_toolchains(ws, proposal, spec)
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="plan9-verify-", dir=output.parent))
    archived_spec = evidence / "spec.json"
    write_json(archived_spec, spec)
    receipt = {"schema_version": 1, "proposal": ref(ws, proposal_path), "spec": ref(ws, archived_spec),
               "base_commit": proposal["base_commit"], "result_tree": tree, "evidence_dir": ws.relative(evidence),
               "host": {"system": sys.platform, "machine": platform.machine()}, "checks": [], "status": "fail"}
    checkout = evidence / "source"
    try:
        checkout = ws.checkout(tree, checkout)
        receipt["source"] = ws.relative(checkout)
        ensure_tree(ws, checkout, tree, {})
        overlays = add_overlays(ws, checkout, spec)
        receipt["overlays"] = overlays
        check_coverage_scope(ws, proposal, checks, checkout)

        def ensure_source():
            ensure_tree(ws, checkout, tree, overlays)
            verify_inputs(ws, checkout, proposal, spec)

        with tempfile.TemporaryDirectory(prefix="build-", dir=evidence) as temp:
            ordered = sorted(checks.values(), key=lambda check: CHECK_ORDER[check["kind"]])
            for required in ordered:
                if required["kind"] in DRIVER_KINDS and any(item["status"] != "pass" for item in receipt["checks"]):
                    result = blocked_check(ws, evidence, required, "A prerequisite verification check failed or was blocked.")
                else:
                    result = run_check(ws, required, spec["checks"][required["id"]], spec, checkout,
                                       evidence, Path(temp), ensure_source, toolchains, summary_version, tree)
                receipt["checks"].append(result)
                ensure_source()
        if all(result["status"] == "pass" for result in receipt["checks"]):
            receipt["status"] = "pass"
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        receipt["error"] = str(exc)
    except KeyboardInterrupt:
        receipt["error"] = "Verification interrupted"
    write_json(output, receipt)
    return receipt


def validate_receipt(workspace, proposal_path, verification_path):
    """Validate the evidence for the exact proposal before allowing patch publication."""
    ws = workspace
    proposal_path, verification_path = ws.path(proposal_path), ws.path(verification_path)
    proposal, receipt = read_json(proposal_path), read_json(verification_path)
    required = required_checks(proposal)
    if (receipt.get("schema_version") != 1 or receipt.get("status") != "pass"
            or receipt.get("proposal") != ref(ws, proposal_path)
            or receipt.get("base_commit") != proposal.get("base_commit")
            or receipt.get("result_tree") != proposal.get("result_tree")):
        raise WorkspaceError("Verification did not pass for this exact proposal")
    summary_version = proposal.get("driver_summary_version")
    spec = load_spec(read_json(verify_ref(ws, receipt["spec"])), required, summary_version)
    toolchains = locked_toolchains(ws, proposal, spec)
    checkout = ws.path(receipt["source"])
    evidence = ws.path(receipt["evidence_dir"])
    if checkout != evidence / "source":
        raise WorkspaceError("Verification source is outside its recorded evidence directory")
    declared_overlays = {relative_path(item["target"]).as_posix(): item["source"]["sha256"]
                         for item in spec.get("overlays", [])}
    if receipt.get("overlays") != declared_overlays:
        raise WorkspaceError("Verification overlay record does not match the spec")
    ensure_tree(ws, checkout, proposal["result_tree"], declared_overlays)
    verify_inputs(ws, checkout, proposal, spec)
    check_coverage_scope(ws, proposal, required, checkout)
    checks = receipt["checks"]
    if len(checks) != len(required) or {check["id"] for check in checks} != set(required):
        raise WorkspaceError("Verification evidence does not cover every required check")
    for result in checks:
        name, kind = result["id"], result["kind"]
        if kind != required[name]["kind"] or result.get("status") != "pass" or type(result.get("exit_code")) is not int or result["exit_code"] != 0:
            raise WorkspaceError("Verification evidence failed for " + name)
        directory = evidence / name
        log = verify_ref(ws, result["log"])
        env_log = verify_ref(ws, result["go_env"])
        if log != directory / "run.log" or env_log != directory / "go-env.json":
            raise WorkspaceError("Verification logs belong to a different check: " + name)
        effective = read_json(env_log)
        details = spec["checks"][name]
        cwd = local_path(checkout, details.get("cwd", "."))
        arch = BUILD_KINDS.get(kind, "arm64")
        if (result["cwd"] != ws.relative(cwd) or result["env"].get("GOARCH") != arch
                or result["env"].get("GOOS") != "linux"):
            raise WorkspaceError("Verification source directory or build target does not match " + name)
        verify_go_environment(ws, checkout, cwd, details, effective, arch)
        if any(result["assembler_sha256"] != identity["assembler_sha256"] for identity in toolchains):
            raise WorkspaceError("Verification assembler evidence does not match " + name)
        if kind in BUILD_KINDS:
            continue
        if receipt["host"].get("system") != "linux" or receipt["host"].get("machine", "").lower() not in ("aarch64", "arm64"):
            raise WorkspaceError("Native ARM verification is missing for " + name)
        binary = verify_ref(ws, result["binary"])
        if (result.get("build_exit_code") != 0 or binary != directory / "project.test"
                or not arm64_binary(binary) or verify_ref(ws, result["build_log"]) != directory / "build.log"):
            raise WorkspaceError("Verification binary is missing or incompatible for " + name)
        if kind in TEST_KINDS:
            tests, passed = test_results(log, required[name]["tests"])
            if not passed or result.get("tests") != tests:
                raise WorkspaceError("Required named Go tests did not pass for " + name)
        else:
            for artifact in spec["checks"][name]["inputs"]:
                verify_ref(ws, artifact)
            artifacts = [verify_ref(ws, artifact) for artifact in result["artifacts"]]
            expected = [local_path(directory, item) for item in details["artifacts"]]
            if artifacts != expected or any(not artifact.stat().st_size for artifact in artifacts):
                raise WorkspaceError("Verification artifacts are missing for " + name)
            if summary_version == 1 and result.get("summary") != driver_summary(
                    ws, required[name], details, result, directory, proposal["result_tree"], spec["go"]["sha256"]):
                raise WorkspaceError("Verification summary does not match its evidence for " + name)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Execute the checks and archive a verification receipt")
    for name in ("proposal", "spec", "output"):
        run.add_argument("--" + name, required=True)
    args = parser.parse_args()
    try:
        ws = Workspace(args.work_dir, args.repo)
        result = verify(ws, args.proposal, args.spec, args.output)
        print(json.dumps({"status": result["status"], "verification": ws.relative(args.output),
                          "evidence_dir": result["evidence_dir"]}, ensure_ascii=False))
        return 0 if result["status"] == "pass" else 1
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
