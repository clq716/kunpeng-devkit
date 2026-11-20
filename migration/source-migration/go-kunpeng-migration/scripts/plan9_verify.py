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
from time import monotonic
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_assembly_files import go_assembly_files, tracked_config, verify_go_flags
from plan9_resources import asm_symbol_name as symbol_name
import plan9_assertion_reuse as assertion_reuse
import plan9_bench_reuse as bench_reuse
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
        if "reusable_result" in details and (kind not in TEST_KINDS or type(details["reusable_result"]) is not bool):
            raise WorkspaceError("reusable_result applies only to repeatable named Go assertions: " + name)
        if type(details.get("timeout_seconds", 600)) is not int or details.get("timeout_seconds", 600) <= 0:
            raise WorkspaceError("Expected a positive timeout_seconds for " + name)
        relative_path(details.get("cwd", "."))
        if not isinstance(details.get("inputs", []), list):
            raise WorkspaceError("Expected an inputs array for " + name)
        if kind in BUILD_KINDS:
            strings(details.get("args"), name + ".args", nonempty=True)
            if "output" in details:
                output = relative_path(details["output"])
                if kind == "asmdecl" or not output.parts or output.parts[0] in ("go-env.json", "run.log", "assembly-inputs.json"):
                    raise WorkspaceError("Expected a build output separate from the verification logs: " + name)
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
    for receipt, plan in fallback_trials(ws, proposal):
        entry = plan["first_entry"]
        expected_package = verify_ref(ws, receipt["files"]["package.log"]).read_text().strip()
        for check in proposal["required_checks"]:
            if (check["kind"] != "fallback" or check.get("candidate_id") or entry["test"] not in check["tests"]):
                continue
            detail = spec["checks"][check["id"]]
            package = detail["package"]
            directory = relative_path(detail.get("cwd", ".")) / package
            if package == expected_package or ((package == "." or package.startswith("./")) and
                                               directory == Path(entry["file"]).parent):
                break
        else:
            raise WorkspaceError("Run the frozen fallback differential in its actual production Go package")
        for overlay in entry["overlays"]:
            if installed.get(overlay["target"]) != overlay["source"]:
                raise WorkspaceError("Install the exact external test inputs used by the retained Go entry trial")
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


def read_test_events(log, tests=None):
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
                if name and (tests is None or name in tests):
                    if action == "run":
                        seen.add(name)
                    elif action in ("pass", "skip", "fail"):
                        if outcomes.get(name) not in ("fail", "skip"):
                            outcomes[name] = action
                elif not name and action in ("pass", "skip", "fail"):
                    package_outcome = action
    return {name: outcomes.get(name, "missing") for name in seen}, package_outcome == "pass"


def named_outcomes(observed, package_passed, tests):
    results = {name: observed.get(name, "missing") for name in tests}
    return results, package_passed and all(result == "pass" for result in results.values())


def test_results(log, tests):
    return named_outcomes(*read_test_events(log, tests), tests)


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
    selected = usage.get("arm64_assembly_selection", {}).get("selected")
    for item in placements:
        target = item.get("target")
        if (target and target["file"].endswith(".s") and target.get("kind") != "data"
                and (selected is None or target["file"] in selected)):
            key = item["candidate_id"], item["revision"]
            if (target["file"], symbol_name(target["symbol"])) not in scopes.get(key, set()):
                raise WorkspaceError("Coverage scope omits a delivered assembly symbol: " + target["symbol"])


def verify_assembly_inputs(ws, proposal, checks, receipt, spec):
    usage = proposal.get("resource_usage", {})
    selection = usage.get("arm64_assembly_selection")
    if selection is None:
        return
    required = {target["path"] for check in checks.values() if check["kind"] == "coverage"
                for target in check["scope"]}
    by_build = selection.get("by_build")
    if by_build is not None and set(by_build) != {name for name, item in checks.items() if item["kind"] == "arm64_build"}:
        raise WorkspaceError("Give every planned ARM64 build its matching verification check ID")
    considered = set(selection["considered"])
    selected = set()
    for check in receipt["checks"]:
        if check["kind"] == "arm64_build":
            if "assembly_inputs" not in check:
                raise WorkspaceError("Re-run the ARM64 build to capture its assembly inputs")
            path = verify_ref(ws, check["assembly_inputs"])
            if path != ws.path(receipt["evidence_dir"]) / check["id"] / "assembly-inputs.json":
                raise WorkspaceError("Assembly selection evidence belongs to another build")
            record = read_json(path)
            if (record["result_tree"] != proposal["result_tree"] or record["go"] != spec["go"]
                    or record["build_argv"] != check["argv"] or record["cwd"] != check["cwd"]
                    or check["argv"][:3] != [spec["go"]["path"], "build", "-o"]
                    or check["argv"][4:] != spec["checks"][check["id"]]["args"]
                    or record["env"] != check["env"]):
                raise WorkspaceError("Assembly selection does not match the verified ARM64 build")
            if by_build is not None and set(by_build[check["id"]]) != considered.intersection(record["files"]):
                raise WorkspaceError("Actual ARM64 assembly inputs differ for build " + check["id"])
            selected.update(record["files"])
    planned = set(selection["selected"])
    actual = considered & selected
    if actual != planned:
        raise WorkspaceError("ARM64 build targets and the prepared assembly selection disagree: "
                             + ", ".join(sorted(actual ^ planned)) + "; align the build settings and prepare again")
    missing = required - selected
    if missing:
        raise WorkspaceError("Verified ARM64 build targets do not select these assembly files: " + ", ".join(sorted(missing)))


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
        if summary.get("comparison") or summary.get("intent") == "default":
            row["candidate_variant"] = item["candidate_variant"]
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
ENTRY_CONTEXT = ("candidate_id", "revision", "result_tree", "entry", "function_id", "region_id", "template_id")
ENTRY_IDENTITY = ("check_id", *ENTRY_CONTEXT)
COMPARISON_PURPOSES = ("fusion", "sve_increment", "combined", "selection")


def comparison_paths(purpose, modes):
    baseline, candidate = (modes[label] for label in ENTRY_MODES)
    if any(not isinstance(mode.get("variant"), str) or not ID.fullmatch(mode["variant"])
           for mode in modes.values()):
        raise WorkspaceError("Each comparison mode needs a stable implementation variant")
    changes_variant = baseline["variant"] != candidate["variant"]
    changes_route = baseline["route"] != candidate["route"]
    if purpose == "selection":
        if changes_route and not changes_variant:
            raise WorkspaceError("Different routes must have distinct implementation variants")
        return changes_variant
    if purpose == "fusion" and (changes_route or baseline["route"] == "sve"):
        raise WorkspaceError("A fusion comparison must hold the route fixed without SVE")
    if purpose != "fusion" and changes_route and (
            not changes_variant or baseline["route"] == "sve" or candidate["route"] != "sve"):
        raise WorkspaceError(f"The {purpose} comparison must switch from a non-SVE control to a distinct SVE variant")
    if purpose == "sve_increment" and changes_variant and not changes_route:
        raise WorkspaceError("An SVE increment comparison cannot change only the implementation variant")
    return changes_variant


def entry_spec(workspace, reference):
    spec = read_json(verify_ref(workspace, reference))
    default = spec.get("intent") == "default"
    keys = ("check_id", "result_tree", "entry") if default else (
        "check_id", "candidate_id", "result_tree", "entry", "function_id",
    )
    has_candidate = "candidate_id" in spec or "revision" in spec
    if (spec.get("schema_version") != 1
            or ((not default or has_candidate) and (type(spec.get("revision")) is not int
                or spec["revision"] < 1 or not isinstance(spec.get("candidate_id"), str) or not spec["candidate_id"].strip()))
            or any(not isinstance(spec.get(key), str) or not spec[key].strip() for key in keys)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", spec.get("switch_env", ""))):
        raise WorkspaceError("Invalid same-entry comparison identity")
    if spec.get("intent", "comparison") not in ("comparison", "default") or (default and "comparison" in spec):
        raise WorkspaceError("Invalid performance entry intent")
    comparison = spec.get("comparison")
    if "comparison" in spec and (not isinstance(comparison, dict) or set(comparison) - {"purpose", "scope"}
            or comparison.get("purpose") not in COMPARISON_PURPOSES
            or ("scope" in comparison and comparison["scope"] not in ("host", "public"))):
        raise WorkspaceError("Expected a supported comparison purpose and optional host or public scope")
    if "differential_tests" in spec:
        tests = spec["differential_tests"]
        if (default or not isinstance(tests, list) or not tests
                or any(not isinstance(test, str) or not re.fullmatch(r"Test\w+(?:/[^\s/]+)*", test) for test in tests)
                or len(tests) != len(set(tests))):
            raise WorkspaceError("Freeze distinct differential tests for the comparison modes")
    workloads = spec["workloads"]
    if not isinstance(workloads, list) or not workloads:
        raise WorkspaceError("Freeze at least one workload for same-entry comparison")
    names = set()
    compares_paths = False
    uses_sve = False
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
        if default:
            if "modes" in workload:
                raise WorkspaceError("A default workload cannot force comparison modes")
            default_mode = workload["default"]
            if (not isinstance(default_mode, dict) or "value" in default_mode or not isinstance(default_mode.get("variant"), str)
                    or not ID.fullmatch(default_mode["variant"]) or not isinstance(default_mode.get("route"), str)
                    or not default_mode["route"].strip() or not isinstance(default_mode.get("test"), str)
                    or not re.fullmatch(r"Test\w+(?:/[^\s/]+)*", default_mode["test"])):
                raise WorkspaceError("Freeze the variant, route and named test of the unforced default entry")
            baseline = workload.get("baseline")
            if "baseline" in workload:
                if (not isinstance(baseline, dict) or baseline.get("kind") not in ("original_arm64", "arm64_scalar")
                        or not isinstance(baseline.get("identity"), str) or not ID.fullmatch(baseline["identity"])
                        or (baseline["kind"] == "original_arm64" and "value" in baseline)
                        or ("value" in baseline and (not isinstance(baseline["value"], str)
                                                     or not baseline["value"] or "\0" in baseline["value"]))
                        or ("test" in baseline) != ("route" in baseline)
                        or ("test" in baseline and (not isinstance(baseline["test"], str)
                                                    or not re.fullmatch(r"Test\w+(?:/[^\s/]+)*", baseline["test"])
                                                    or not isinstance(baseline["route"], str) or not baseline["route"].strip()))
                        or (baseline["kind"] == "arm64_scalar"
                            and (baseline.get("route") not in ("scalar", "go", "pure_go") or "test" not in baseline))):
                    raise WorkspaceError("Invalid frozen comparison for the default entry")
                checkout = Workspace(workspace.root, baseline.get("checkout", workspace.repo))
                checkout.tree(baseline["tree"])
                if not arm64_binary(verify_ref(workspace, baseline["binary"])):
                    raise WorkspaceError("Default comparison requires a Linux/arm64 baseline binary")
            continue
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
        if comparison:
            compares_paths |= comparison_paths(comparison["purpose"], modes)
            uses_sve |= modes["candidate"]["route"] == "sve" and modes["baseline"]["route"] != "sve"
        else:
            compares_paths |= modes["baseline"]["route"] != modes["candidate"]["route"]
    if not default and not compares_paths:
        raise WorkspaceError("At least one workload must exercise different dispatched paths")
    if comparison and comparison["purpose"] == "combined" and not uses_sve:
        raise WorkspaceError("A combined comparison must include a workload exercising SVE")
    return spec


def activation_event(path, spec, workload, mode, *, switch_unset=None):
    name = mode["test"]
    if not test_results(path, [name])[1]:
        raise WorkspaceError("Required activation test did not pass: " + name)
    expected = {"entry": spec["entry"], "workload": workload["id"],
                "input_sha256": workload["input"]["sha256"], "unit": workload["unit"],
                "work_per_op": workload["work_per_op"], "route": mode["route"]}
    comparison = spec.get("comparison")
    if comparison or switch_unset is not None:
        expected["variant"] = mode["variant"]
    if switch_unset is not None:
        expected["switch_unset"] = switch_unset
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
            or (switch_unset is not None and events[0].get("switch_unset") is not switch_unset)
            or type(events[0].get("calls")) is not int or events[0]["calls"] <= 0):
        raise WorkspaceError("Activation evidence does not match the frozen entry, workload and route: " + name)
    event = events[0]
    vector_work = event.get("vector_work", 0)
    # Older NEON receipts may have no counter. A regional NEON claim requires it below.
    route = mode["route"]
    if (type(vector_work) is not int or vector_work < 0 or route == "sve" and not vector_work
            or route not in {"sve", "neon"} and vector_work):
        raise WorkspaceError("Measured vector_work does not match the active ISA: " + name)
    if vector_work:
        for field in ("function_id", "region_id", "template_id"):
            if field in spec and event.get(field) != spec[field]:
                raise WorkspaceError(f"Measured vector_work belongs to a different {route.upper()} path: " + name)
    if comparison:
        committed = event.get("committed", 0)
        if type(committed) is not int or committed < 0:
            raise WorkspaceError("Activation committed work must be a nonnegative integer: " + name)
        modes = workload["modes"]
        if (comparison["purpose"] in ("fusion", "combined") and mode == modes["candidate"]
                and mode["variant"] != modes["baseline"]["variant"] and committed == 0):
            raise WorkspaceError("Fusion activation did not commit a nonzero batch: " + name)
    return event


def checked_same_entry(workspace, summary, evidence, *, binary=None, result_tree=None, go_sha256=None, expected=None):
    receipt = summary["same_entry"]
    spec = entry_spec(workspace, receipt["spec"])
    keys = (*ENTRY_IDENTITY, "comparison")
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
    comparison = spec.get("comparison")
    if comparison:
        sampling = receipt.get("sampling")
        if (not isinstance(sampling, dict) or type(sampling.get("samples")) is not int or sampling["samples"] < 10
                or not isinstance(sampling.get("benchtime"), str) or not sampling["benchtime"].strip()):
            raise WorkspaceError("Record the sample count and benchmark duration for the comparison")
    measurements = summary["measurements"]
    runs = receipt["workloads"]
    if len(spec["workloads"]) != len(measurements) or len(measurements) != len(runs):
        raise WorkspaceError("Missing same-entry workload measurements")
    parsed = []
    artifacts = set()
    for workload, measured, run in zip(spec["workloads"], measurements, runs):
        modes = workload["modes"]
        name = workload["benchmark"]
        baseline_mode = modes["baseline"]
        baseline_identity = baseline_mode["variant" if comparison else "route"]
        if (run["id"] != workload["id"] or measured["entry"] != spec["entry"]
                or measured["conditions"] != workload["conditions"] or measured["benchmark"] != name
                or measured["baseline"]["kind"] != "same_entry"
                or measured["baseline"]["identity"] != baseline_identity
                or (comparison and measured.get("candidate_variant") != modes["candidate"]["variant"])):
            raise WorkspaceError("Same-entry measurement differs from its frozen workload: " + workload["id"])
        activations = run["activation"]
        if set(activations) != set(ENTRY_MODES):
            raise WorkspaceError("Missing named activation for " + workload["id"])
        paths = {label: evidence(filename) for label, filename in activations.items()}
        if len(set(paths.values())) != len(ENTRY_MODES) or artifacts.intersection(paths.values()):
            raise WorkspaceError("Mode activation evidence must be distinct for " + workload["id"])
        artifacts.update(paths.values())
        events = {label: activation_event(paths[label], spec, workload, modes[label])
                  for label in ENTRY_MODES}
        count = len(run["rounds"])
        if count < 20 or count % 2 or (comparison and count != 2 * sampling["samples"]):
            raise WorkspaceError("Each mode requires at least ten independent sample processes")
        if "differential_tests" in spec:
            differential = run["differential"]
            if set(differential) != set(ENTRY_MODES):
                raise WorkspaceError("Missing differential tests for the comparison modes")
            for label, tests in differential.items():
                if set(tests) != set(spec["differential_tests"]):
                    raise WorkspaceError("Comparison did not execute its frozen differential tests")
                for test, filename in tests.items():
                    path = evidence(filename)
                    if path == paths[label] and test == modes[label]["test"]:
                        continue  # The identical invocation proved both the assertion and actual dispatch.
                    if path in artifacts or not test_results(path, [test])[1]:
                        raise WorkspaceError("Comparison differential evidence failed: " + test)
                    artifacts.add(path)
        groups = {label: [] for label in ENTRY_MODES}
        for number, sample in enumerate(run["rounds"]):
            order = ENTRY_MODES if (number // 2) % 2 == 0 else ENTRY_MODES[::-1]
            label = order[number % 2]
            path = evidence(sample["artifact"])
            if sample["round"] != number // 2 + 1 or sample["mode"] != label or path in artifacts:
                raise WorkspaceError("Same-entry sample processes are not distinct and interleaved")
            artifacts.add(path)
            values = benchmark_samples(path, name, only=True)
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
                       "vector_work": {label: events[label].get("vector_work", 0) for label in ENTRY_MODES},
                       "tests": {label: modes[label]["test"] for label in ENTRY_MODES}})
        if comparison:
            parsed[-1].update(variants={label: modes[label]["variant"] for label in ENTRY_MODES},
                              committed={label: events[label].get("committed", 0) for label in ENTRY_MODES})
    return {"spec": receipt["spec"], "binary": recorded_binary, "workloads": parsed,
            **({"differential_tests": spec["differential_tests"]} if "differential_tests" in spec else {}),
            **({"comparison": comparison} if comparison else {})}


def check_regional_dispatch(checked, tests=None, differential_tests=(), *, isa="sve"):
    workloads = checked["workloads"]
    observed = {name for item in workloads for name in item["tests"].values()}
    if tests is not None and not observed <= set(tests):
        raise WorkspaceError("Regional performance used an unfrozen activation test")
    if set(differential_tests) - set(checked.get("differential_tests", [])):
        raise WorkspaceError("Execute the archived regional differential tests in both comparison modes")
    if isa == "scalar":
        if not any(item["routes"]["candidate"] == "scalar" for item in workloads):
            raise WorkspaceError("The workload did not exercise the scalar candidate")
    elif isa not in {"sve", "neon"} or not any(item["routes"]["candidate"] == isa and item["routes"]["baseline"] != isa
               and item["vector_work"]["candidate"] > 0 for item in workloads):
        raise WorkspaceError(f"Regional performance must show the actual {isa.upper()} path against a different route")


def checked_default_entry(workspace, summary, evidence, *, binary=None, result_tree=None, go_sha256=None):
    receipt = summary["default_entry"]
    spec = entry_spec(workspace, receipt["spec"])
    if (spec.get("intent") != "default" or summary.get("intent") != "default"
            or any(summary.get(key) != spec.get(key) for key in ENTRY_IDENTITY)
            or (result_tree is not None and spec["result_tree"] != result_tree)):
        raise WorkspaceError("Default-entry receipt differs from its frozen final-tree spec")
    recorded_binary = receipt["binary"]
    if (not arm64_binary(verify_ref(workspace, recorded_binary))
            or recorded_binary["sha256"] != summary["binary_sha256"]
            or (binary is not None and recorded_binary != binary)):
        raise WorkspaceError("Default entry used a different or non-arm64 binary")
    if (receipt["switch_env"] != spec["switch_env"] or receipt.get("switch_unset") is not True
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("go_sha256", ""))
            or (go_sha256 is not None and receipt["go_sha256"] != go_sha256)):
        raise WorkspaceError("Use the pinned Go and leave the test-only switch unset at the default entry")
    host, sampling = receipt["host"], receipt["sampling"]
    if (host.get("system") != "Linux" or host.get("machine") not in ("aarch64", "arm64")
            or not host.get("node") or not host.get("release")
            or type(sampling.get("samples")) is not int or sampling["samples"] < 10
            or not isinstance(sampling.get("benchtime"), str) or not sampling["benchtime"].strip()):
        raise WorkspaceError("Record the native host and at least ten independent default-entry samples")
    if (any("baseline" in work for work in spec["workloads"])
            and not re.fullmatch(r"[0-9a-f]{64}", receipt.get("benchstat_sha256", ""))):
        raise WorkspaceError("Default-entry comparisons require a pinned benchstat")
    if not len(summary["measurements"]) == len(receipt["workloads"]) == len(spec["workloads"]):
        raise WorkspaceError("Missing final default-entry workloads")
    parsed = []
    for work, measured, run in zip(spec["workloads"], summary["measurements"], receipt["workloads"]):
        name, mode, baseline = work["benchmark"], work["default"], work.get("baseline")
        if (run["id"] != work["id"] or measured["entry"] != spec["entry"]
                or measured["conditions"] != work["conditions"] or measured["benchmark"] != name
                or measured.get("candidate_variant") != mode["variant"]
                or measured["baseline"]["kind"] != (baseline["kind"] if baseline else "absolute")
                or (baseline and measured["baseline"].get("identity") != baseline["identity"])):
            raise WorkspaceError("Default measurement differs from its frozen workload: " + work["id"])
        default_event = activation_event(evidence(run["activation"]), spec, work, mode, switch_unset=True)
        artifacts = {run["activation"]}
        if baseline and "test" in baseline:
            activation = run["baseline_activation"]
            if activation in artifacts:
                raise WorkspaceError("Default and baseline activation samples must be distinct")
            activation_event(evidence(activation), spec, work, {**baseline, "variant": baseline["identity"]},
                             switch_unset="value" not in baseline)
            artifacts.add(activation)
        elif "baseline_activation" in run:
            raise WorkspaceError("Unexpected default baseline activation")
        labels = ("baseline", "default") if baseline else ("default",)
        rounds = run["rounds"]
        if len(rounds) != len(labels) * sampling["samples"]:
            raise WorkspaceError("Default-entry sampling count differs from its receipt")
        groups = {label: [] for label in labels}
        for index, sample in enumerate(rounds):
            index_round, index_mode = divmod(index, len(labels))
            order = labels if index_round % 2 == 0 else labels[::-1]
            label = order[index_mode]
            filename = sample["artifact"]
            if sample["round"] != index_round + 1 or sample["mode"] != label or filename in artifacts:
                raise WorkspaceError("Default-entry processes must be distinct and interleaved")
            artifacts.add(filename)
            values = benchmark_samples(evidence(filename), name, only=True)
            if len(values) != 1 or values[0] <= 0:
                raise WorkspaceError("Expected one positive default-entry timing per process")
            groups[label].extend(values)
        files = {"default": measured["candidate_samples"]}
        if baseline:
            files["baseline"] = measured["baseline"]["samples"]
        combined = set(files.values())
        if len(combined) != len(files) or combined & artifacts:
            raise WorkspaceError("Keep combined default-entry samples separate from their individual runs")
        for label, filename in files.items():
            if benchmark_samples(evidence(filename), name, only=True) != groups[label]:
                raise WorkspaceError("Default-entry combined samples differ from their individual runs")
        parsed.append({"id": work["id"], "input": work["input"], "route": mode["route"],
                       "variant": mode["variant"], "test": mode["test"], "unit": work["unit"],
                       "vector_work": default_event.get("vector_work", 0),
                       "work_per_op": work["work_per_op"],
                       **({"baseline": baseline} if baseline else {})})
    return {"spec": receipt["spec"], "binary": recorded_binary, "workloads": parsed,
            "host": host, "go_sha256": receipt["go_sha256"], "sampling": sampling}


def read_entry_receipt(workspace, evidence_ref):
    path = verify_ref(workspace, evidence_ref)
    summary = read_json(path)
    if summary.get("schema_version") != 1 or summary.get("kind") != "performance":
        raise WorkspaceError("Expected a version 1 same-entry performance receipt")
    receipt = summary.get("same_entry")
    if not isinstance(receipt, dict):
        raise WorkspaceError("Expected a same-entry comparison receipt")
    refs = {item["path"]: item for item in receipt["artifacts"]}
    if len(refs) != len(receipt["artifacts"]):
        raise WorkspaceError("Repeated performance artifact reference")

    def evidence(name):
        key = workspace.relative(local_path(path.parent, name))
        if key not in refs:
            raise WorkspaceError("Missing performance artifact: " + name)
        return verify_ref(workspace, refs[key])

    return summary, evidence


def validate_regional_measurement(workspace, evidence_ref, archive, entry):
    """Validate same-entry evidence retained for a regional candidate outside the final delivery."""
    summary, evidence = read_entry_receipt(workspace, evidence_ref)
    expected = {key: archive[key] for key in ("candidate_id", "revision", "result_tree")}
    expected.update({key: entry[key] for key in ("entry", "function_id", "region_id", "template_id")
                     if key in entry})
    checked = checked_same_entry(workspace, summary, evidence, expected=expected,
                                 go_sha256=archive["toolchain"]["binary_sha256"])
    frozen = {item["archived"]["sha256"] for item in archive["validation_inputs"]}
    if any(workload["input"]["sha256"] not in frozen for workload in checked["workloads"]):
        raise WorkspaceError("Regional performance did not use frozen candidate inputs")
    integration = entry.get("integration")
    check_regional_dispatch(checked, integration["dispatch_tests"] if integration is not None else None,
                            archive.get("differential_tests", []), isa=entry.get("isa", "sve"))
    return {**performance_summary(summary, evidence), "same_entry": checked}


def validate_comparison_pair(workspace, fusion_ref, sve_ref, combined_ref=None):
    """Check the shared non-SVE fused variant across independently measured comparisons."""
    references = {"fusion": fusion_ref, "sve_increment": sve_ref}
    if combined_ref is not None:
        references["combined"] = combined_ref
    results, specifications, contexts = {}, {}, {}
    for purpose, reference in references.items():
        summary, evidence = read_entry_receipt(workspace, reference)
        receipt = summary["same_entry"]
        checked = checked_same_entry(workspace, summary, evidence)
        spec = entry_spec(workspace, receipt["spec"])
        if spec.get("comparison", {}).get("purpose") != purpose:
            raise WorkspaceError("Expected a receipt for " + purpose)
        workspace.tree(spec["result_tree"])
        contexts[purpose] = (
            tuple(spec.get(key) for key in (*ENTRY_CONTEXT, "switch_env")),
            spec["comparison"].get("scope"), checked["binary"]["sha256"], receipt["host"],
            receipt["go_sha256"], receipt["benchstat_sha256"], receipt["sampling"],
        )
        specifications[purpose] = {workload["id"]: workload for workload in spec["workloads"]}
        results[purpose] = {"receipt": reference, **performance_summary(summary, evidence), "same_entry": checked}
    if any(context != contexts["fusion"] for context in contexts.values()):
        raise WorkspaceError("Comparison receipts must use the same entry, scope, tree, binary, host and tools")

    fusion, incremental = (specifications[name] for name in ("fusion", "sve_increment"))
    if any(set(workloads) != set(fusion) for workloads in specifications.values()):
        raise WorkspaceError("Comparison receipts must use the same workload IDs")
    observed = {name: {item["id"]: item for item in data["same_entry"]["workloads"]}
                for name, data in results.items()}
    workload_fields = ("unit", "work_per_op", "conditions", "benchmark", "selector")
    for workload_id, left in fusion.items():
        for workloads in specifications.values():
            item = workloads[workload_id]
            if (item["input"]["sha256"] != left["input"]["sha256"]
                    or any(item[key] != left[key] for key in workload_fields)):
                raise WorkspaceError("Comparison receipts disagree about the frozen workload: " + workload_id)
        unfused, fused = (left["modes"][label] for label in ENTRY_MODES)
        right = incremental[workload_id]["modes"]
        if right["baseline"] != fused:
            raise WorkspaceError("Comparison receipts do not share the same fused control: " + workload_id)
        is_fused = unfused["variant"] != fused["variant"]
        uses_sve = right["candidate"]["variant"] != fused["variant"]
        committed = observed["sve_increment"][workload_id]["committed"]
        if uses_sve and not is_fused:
            raise WorkspaceError("An SVE increment requires an active fused control for the workload: " + workload_id)
        if is_fused and committed["baseline"] == 0:
            raise WorkspaceError("The common fused control did not commit work in both comparisons: " + workload_id)
        if uses_sve and committed["candidate"] == 0:
            raise WorkspaceError("The fused SVE variant did not commit work: " + workload_id)
        if combined_ref is not None and specifications["combined"][workload_id]["modes"] != {
            "baseline": unfused, "candidate": right["candidate"],
        }:
            raise WorkspaceError("Combined comparison does not match the unfused and SVE variants: " + workload_id)
    return {"status": "verified", "comparisons": results}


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
    if required.get("intent") == "entry_selection" and (
            "same_entry" not in summary or summary.get("comparison", {}).get("purpose") != "selection"):
        raise WorkspaceError("Entry selection requires a verified same-entry selection comparison")
    checked = (coverage_summary(summary, required, evidence) if required["kind"] == "coverage"
               else performance_summary(summary, evidence))
    if required.get("intent") == "public_default":
        if "default_entry" not in summary or "same_entry" in summary:
            raise WorkspaceError("Require an unforced final default-entry receipt")
        default = checked_default_entry(ws, summary, evidence, binary=result["binary"],
                                        result_tree=result_tree, go_sha256=go_sha256)
        frozen = {item["sha256"] for item in details["inputs"]}
        if default["spec"]["sha256"] not in frozen or any(
                row["input"]["sha256"] not in frozen for row in default["workloads"]):
            raise WorkspaceError("Default-entry spec and workloads must be frozen verification inputs")
        checked["default_entry"] = default
    elif required["kind"] == "performance" and "default_entry" in summary:
        raise WorkspaceError("A default receipt needs an explicit public_default check")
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
            check_regional_dispatch(checked["same_entry"], regional["dispatch_tests"],
                                    regional.get("differential_tests", []), isa=regional.get("isa", "sve"))
    if "benchmark_origin" in summary:
        origin = summary["benchmark_origin"]
        old = bench_reuse.original(ws, origin, required, details, result, result_tree, go_sha256)
        if not old.get("sampling_identity") or bench_reuse.content(old) != bench_reuse.content(summary):
            raise WorkspaceError("Restored benchmark differs from its original measurement")
        checked["benchmark_origin"] = origin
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


def verify_go_environment(ws, checkout, cwd, details, effective, arch):
    if effective.get("GOOS") != "linux" or effective.get("GOARCH") != arch:
        raise WorkspaceError("Go verification target differs from the required architecture")
    for key in ("GOWORK", "GOMOD"):
        if effective.get(key) not in (None, "", "off", os.devnull):
            tracked_config(ws, checkout, cwd, effective[key])
    verify_go_flags(ws, checkout, cwd, shlex.split(effective.get("GOFLAGS", "")))
    verify_go_flags(ws, checkout, cwd, details.get("args", details.get("build_args", [])))


def fallback_trials(ws, proposal):
    for row in proposal.get("resource_usage", {}).get("function_dispositions", []):
        for reference in row.get("fallback_entries", []):
            receipt = read_json(verify_ref(ws, reference))
            yield receipt, read_json(verify_ref(ws, receipt["resource_plan"]))


def locked_toolchains(ws, proposal, spec):
    toolchains = []
    for receipt, plan in fallback_trials(ws, proposal):
        identity = receipt["toolchain"]
        if (identity["binary_sha256"] != spec["go"]["sha256"]
                or Path(plan["toolchain"]["path"]).resolve() != Path(spec["go"]["path"]).resolve()):
            raise WorkspaceError("Use the locked Go that exercised the retained business entry")
        toolchains.append(identity)
    for candidate in proposal.get("candidates", []):
        recipe = read_json(verify_ref(ws, candidate["replay"]))
        identity = recipe["toolchain"]
        if identity["binary_sha256"] != spec["go"]["sha256"]:
            raise WorkspaceError("Verification Go must match the recorded candidate toolchain")
        toolchains.append(identity)
    return toolchains


def named_test_args(details, required):
    args = details.get("test_args", [])
    if any(arg.lstrip("-").partition("=")[0] in ("test.run", "test.list") for arg in args):
        return args
    names = required["tests"]
    if len(names) == 1:
        selector = "/".join("^" + re.escape(part) + "$" for part in names[0].split("/"))
    else:
        # Top-level alternatives work with old Go versions as well. A caller
        # that needs selected subtests across suites can provide its own selector.
        roots = sorted({name.partition("/")[0] for name in names})
        selector = "^(" + "|".join(re.escape(root) for root in roots) + ")$"
    return ["-test.run=" + selector, *args]


def reusable_test_build(details, effective):
    flags = [*shlex.split(effective.get("GOFLAGS", "")), *details.get("build_args", [])]
    for flag in flags:
        name, _, value = flag.lstrip("-").partition("=")
        if name == "toolexec" or (name == "pgo" and value not in ("auto", "off")):
            return False
    return True


def assertion_selector(args):
    if len(args) == 1 and args[0].startswith("-test.run="):
        return args[0].partition("=")[2]
    return None


def selector_covers(source, target, details, names):
    if source == target:
        return True
    # An explicit invocation (including a wider caller-supplied selector) is
    # its own obligation. A parent also reports PASS after a filtered child:
    # only reuse events at or below the last level filtered by the source.
    return not details.get("test_args") and all(source.count("/") <= name.count("/") for name in names)


def go_settings_digest(cwd, effective):
    filename = effective.get("GOENV")
    if filename and filename != "off" and (cwd / filename).is_file():
        return sha256_file(cwd / filename)
    return None


def build_outputs(ws, directory, output):
    destination = local_path(directory, output)
    if output.endswith("/"):
        if not destination.is_dir():
            raise WorkspaceError("Missing declared build output directory: " + output)
        files = []
        pending = [destination]
        while pending:
            for item in pending.pop().iterdir():
                if item.is_symlink():
                    raise WorkspaceError("Build output contains a symbolic link: " + str(item))
                if item.is_dir():
                    pending.append(item)
                else:
                    files.append(item)
    else:
        files = [destination]
    if not files:
        raise WorkspaceError("Declared build output directory contains no files: " + output)
    recorded = []
    for path in sorted(files):
        if not path.is_file():
            raise WorkspaceError("Missing or invalid declared build output: " + str(path))
        recorded.append({**ref(ws, path), "execute_bits": path.stat().st_mode & 0o111})
    return recorded


def record_reuse(ws, result, kind, prior, files):
    for field, target in files.items():
        shutil.copy2(verify_ref(ws, prior[field]), target)
    result.setdefault("reused", {})[kind] = prior["id"]


def run_check(ws, required, details, spec, checkout, evidence, cache, ensure_source, toolchains,
              summary_version=None, result_tree=None, reuse=None, previous=None, collect_assembly=False):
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
    reuse = reuse if reuse is not None else {"env": {}, "build": {}, "test": {}}
    context = (cwd, tuple(sorted(env.items())), timeout)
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
    env_argv = [go, "env", "-json", "GOFLAGS", "GOWORK", "GOMOD", "GOTOOLDIR", "GOVERSION",
                "GOOS", "GOARCH", "GOENV", "GOARM64", "GOEXPERIMENT", "CGO_ENABLED"]
    prior_env = reuse["env"].get(context)
    same_settings = prior_env is not None and go_settings_digest(cwd, prior_env[1]) == prior_env[2]
    if same_settings:
        record_reuse(ws, result, "env", prior_env[0], {"go_env": env_log})
        code = 0
    else:
        code = run_command(env_argv, cwd, env, env_log, timeout)
    result["go_env"] = ref(ws, env_log)
    if code != 0:
        log.write_text("Could not read the effective Go configuration.\n", encoding="utf-8")
        result.update(status="fail", exit_code=code, log=ref(ws, log))
        return result
    effective = read_json(env_log)
    verify_go_environment(ws, checkout, cwd, details, effective, arch)
    settings_digest = go_settings_digest(cwd, effective)
    assembler_hash = sha256_file(Path(effective["GOTOOLDIR"]) / "asm")
    if any(assembler_hash != identity["assembler_sha256"] for identity in toolchains):
        raise WorkspaceError("Verification assembler differs from the candidate toolchain")
    result["assembler_sha256"] = assembler_hash
    if not same_settings:
        reuse["env"][context] = (result, effective, settings_digest)
    ensure_source()
    if kind in BUILD_KINDS:
        result.update(argv=argv, exit_code=run_command(argv, cwd, env, log, timeout))
        result.update(status="pass" if result["exit_code"] == 0 else "fail", log=ref(ws, log))
        if result["status"] == "pass" and kind == "arm64_build" and collect_assembly:
            selected = go_assembly_files(go, checkout, cwd, env, details["args"], dependencies=True, timeout=timeout)
            inputs = directory / "assembly-inputs.json"
            write_json(inputs, {"result_tree": result_tree, "go": spec["go"], "build_argv": argv,
                                "cwd": result["cwd"], "env": change_env, "files": sorted(selected)})
            result["assembly_inputs"] = ref(ws, inputs)
        if result["status"] == "pass" and "output" in details:
            try:
                result["build_outputs"] = build_outputs(ws, directory, details["output"])
            except (OSError, WorkspaceError) as exc:
                result.update(status="fail", output_error=str(exc))
        return result

    binary = directory / "project.test"
    build_log = directory / "build.log"
    build = [go, "test", "-c", "-o", str(binary), *details.get("build_args", []), details["package"]]
    build_key = (context, assembler_hash, result["go_env"]["sha256"], settings_digest, tuple(build[5:]))
    shareable = reusable_test_build(details, effective)
    prior_build = reuse["build"].get(build_key) if shareable else None
    if prior_build is not None:
        record_reuse(ws, result, "build", prior_build, {"build_log": build_log, "binary": binary})
        code, build = prior_build["build_exit_code"], prior_build["build_argv"]
    else:
        code = run_command(build, cwd, env, build_log, timeout)
    result.update(build_argv=build, build_exit_code=code, build_log=ref(ws, build_log))
    if code != 0 or not binary.is_file() or not arm64_binary(binary):
        log.write_text("A native arm64 test executable was not produced.\n", encoding="utf-8")
        result.update(status="fail", exit_code=None, log=ref(ws, log))
        return result

    result["binary"] = ref(ws, binary)
    ensure_source()
    if shareable and prior_build is None:
        reuse["build"][build_key] = result
    executed_binary = result["binary"]
    if kind in TEST_KINDS:
        if prior_build is not None:
            executed_binary = prior_build["binary"]
        execution_path = verify_ref(ws, executed_binary)
        test_args = named_test_args(details, required)
        argv = [go, "tool", "test2json", "-p", details["package"], str(execution_path), "-test.v", *test_args]
        test_key = (build_key, result["binary"]["sha256"], tuple(
            (artifact["path"], artifact["sha256"]) for artifact in details.get("inputs", [])))
        # Explicit profiling, repeated tests or project-specific test flags may
        # request additional work or outputs.
        selector = assertion_selector(test_args)
        share_test = shareable and selector is not None
        prior_test = None
        if share_test:
            for source, passed_names, owner in reuse["test"].get(test_key, []):
                if (passed_names.issuperset(required["tests"])
                        and ("resumed_from" not in owner or details.get("reusable_result"))
                        and selector_covers(source, selector, details, required["tests"])):
                    prior_test = owner
                    break
        if prior_test is not None:
            record_reuse(ws, result, "test", prior_test, {"log": log})
            argv, code = prior_test["argv"], prior_test["exit_code"]
        else:
            restored = None
            if share_test and details.get("reusable_result"):
                identity = assertion_reuse.assertion_identity(
                    required, details, spec, result_tree, checkout, env, effective, settings_digest, result, test_args)
                if identity:
                    result["assertion_identity"] = identity
                    restored = assertion_reuse.find_previous(
                        ws, previous, required, details, spec, result_tree, result, test_args, test_results)
            if restored:
                origin, old = restored
                shutil.copyfile(verify_ref(ws, old["log"]), log)
                result["resumed_from"] = origin
                argv, code = old["argv"], old["exit_code"]
            else:
                code = run_command(argv, cwd, env, log, timeout)
    else:
        substitutions = {"@BINARY@": str(binary), "@EVIDENCE_DIR@": str(directory)}
        argv = [substitutions.get(value, value) for value in details["argv"]]
        if kind == "performance" and summary_version == 1:
            for reserved in (bench_reuse.CONTEXT, bench_reuse.SOURCE, bench_reuse.SCRATCH):
                env.pop(reserved, None)
            identity = assertion_reuse.assertion_identity(
                required, details, spec, result_tree, checkout, env, effective, settings_digest, result, details["argv"])
            launchers = bench_reuse.driver_tools(details["argv"], cwd, effective) if identity else None
            if launchers is not None:
                result["benchmark_identity"] = assertion_reuse.digest([identity, launchers])
                env[bench_reuse.CONTEXT] = result["benchmark_identity"]
                configured = {**spec.get("env", {}), **details.get("env", {})}
                env[bench_reuse.SCRATCH] = json.dumps({key: env[key] for key in ("GOCACHE", "GOTMPDIR", "GOMODCACHE")
                                                       if key not in configured})
                origin = bench_reuse.previous_source(ws, previous, required, details, result, result_tree,
                                                     spec["go"]["sha256"])
                if origin:
                    env[bench_reuse.SOURCE] = json.dumps(origin)
        code = run_command(argv, cwd, env, log, timeout)
    result.update(argv=argv, exit_code=code, log=ref(ws, log))
    passed = code == 0
    if kind in TEST_KINDS:
        observed, package_passed = read_test_events(log, None if share_test else required["tests"])
        result["tests"], completed = named_outcomes(observed, package_passed, required["tests"])
        passed = passed and completed
        if passed and share_test and "test" not in result.get("reused", {}):
            passed_names = {name for name, status in observed.items() if status == "pass"}
            reuse["test"].setdefault(test_key, []).append((selector, passed_names, result))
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
    if executed_binary != result["binary"]:
        verify_ref(ws, executed_binary)
    result["status"] = "pass" if passed else "fail"
    return result


def blocked_check(ws, evidence, required, reason):
    path = evidence / (required["id"] + ".blocked.log")
    path.write_text(reason + "\n", encoding="utf-8")
    return {"id": required["id"], "kind": required["kind"], "status": "blocked", "exit_code": None,
            "log": ref(ws, path)}


def verify(ws, proposal_path, spec_path, output, resume=None):
    proposal_path, spec_path = ws.path(proposal_path), ws.path(spec_path)
    output = ws.fresh_path(output)
    if output == ws.repo or ws.repo in output.parents:
        raise WorkspaceError("Keep verification receipts outside the candidate repository")
    proposal = read_json(proposal_path)
    from plan9_patch_gate import check_stage_five_proposal
    check_stage_five_proposal(ws, proposal)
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

        collect_assembly = "arm64_assembly_selection" in proposal.get("resource_usage", {})

        def ensure_source():
            ensure_tree(ws, checkout, tree, overlays)
            verify_inputs(ws, checkout, proposal, spec)

        previous = None
        if resume is not None:
            try:
                previous = assertion_reuse.read_previous(ws, resume)
            except (OSError, ValueError) as exc:
                receipt["resume_miss"] = str(exc)

        with tempfile.TemporaryDirectory(prefix="build-", dir=evidence) as temp:
            order = CHECK_ORDER
            if "performance_policy" in proposal:
                order = {**order, "performance": 2, "coverage": 3}
            ordered = sorted(checks.values(), key=lambda check: order[check["kind"]])
            reuse = {"env": {}, "build": {}, "test": {}}
            for required in ordered:
                if (required["kind"] == "coverage" and "performance_policy" in proposal
                        and "performance_selection" not in receipt
                        and all(item["status"] == "pass" for item in receipt["checks"])):
                    evaluate_delivery_performance(ws, proposal, receipt)
                started = monotonic()
                if required["kind"] == "coverage" and receipt.get("performance_selection", {}).get("status") == "fail":
                    result = blocked_check(ws, evidence, required, "Performance policy rejected this delivery configuration.")
                elif required["kind"] in DRIVER_KINDS and any(item["status"] != "pass" for item in receipt["checks"]):
                    result = blocked_check(ws, evidence, required, "A prerequisite verification check failed or was blocked.")
                else:
                    result = run_check(ws, required, spec["checks"][required["id"]], spec, checkout,
                                       evidence, Path(temp), ensure_source, toolchains, summary_version, tree, reuse,
                                       previous, collect_assembly=collect_assembly)
                result["elapsed_seconds"] = round(monotonic() - started, 3)
                receipt["checks"].append(result)
                ensure_source()
        if all(result["status"] == "pass" for result in receipt["checks"]):
            verify_assembly_inputs(ws, proposal, checks, receipt, spec)
            if "performance_policy" in proposal and "performance_selection" not in receipt:
                evaluate_delivery_performance(ws, proposal, receipt)
            if "error" not in receipt:
                receipt["status"] = "pass"
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        receipt["error"] = str(exc)
    except KeyboardInterrupt:
        receipt["error"] = "Verification interrupted"
    write_json(output, receipt)
    return receipt


def evaluate_delivery_performance(ws, proposal, receipt):
    from plan9_performance_gate import performance_selection

    started = monotonic()
    verdict = performance_selection(ws, proposal, receipt["checks"])
    receipt["performance_selection"] = verdict
    receipt["performance_selection_elapsed_seconds"] = round(monotonic() - started, 3)
    if verdict["status"] == "fail":
        receipt["error"] = "Performance selection failed on the final delivery"


def validate_reuse(result, checked, spec, required, effective):
    reused = result.get("reused", {})
    if not isinstance(reused, dict) or reused.keys() - {"env", "build", "test"}:
        raise WorkspaceError("Invalid reused verification evidence for " + result["id"])
    details = spec["checks"][result["id"]]
    for step, owner in reused.items():
        prior = checked.get(owner) if isinstance(owner, str) else None
        error = "Reused " + step + " evidence does not match " + result["id"]
        if prior is None:
            raise WorkspaceError(error)
        previous = spec["checks"][owner]
        if (result["cwd"] != prior["cwd"] or result["env"] != prior["env"]
                or details.get("timeout_seconds", 600) != previous.get("timeout_seconds", 600)
                or result["go_env"]["sha256"] != prior["go_env"]["sha256"]):
            raise WorkspaceError(error)
        if step == "env":
            continue
        if (result["kind"] in BUILD_KINDS or prior["kind"] in BUILD_KINDS
                or details["package"] != previous["package"]
                or details.get("build_args", []) != previous.get("build_args", [])
                or not reusable_test_build(details, effective)
                or result["assembler_sha256"] != prior["assembler_sha256"]
                or result["binary"]["sha256"] != prior["binary"]["sha256"]):
            raise WorkspaceError(error)
        if step == "build" and (result["build_argv"] != prior["build_argv"]
                                or result["build_log"]["sha256"] != prior["build_log"]["sha256"]):
            raise WorkspaceError(error)
        if step == "test":
            args = named_test_args(details, required[result["id"]]) if result["kind"] in TEST_KINDS else []
            selector = assertion_selector(args)
            source = assertion_selector(named_test_args(previous, required[owner])) if prior["kind"] in TEST_KINDS else None
            if (selector is None or source is None
                    or ("resumed_from" in prior and not details.get("reusable_result"))
                    or not selector_covers(source, selector, details, required[result["id"]]["tests"])
                    or result["argv"] != prior["argv"] or result["log"]["sha256"] != prior["log"]["sha256"]
                    or details.get("inputs", []) != previous.get("inputs", [])):
                raise WorkspaceError(error)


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
    checked = {}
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
        validate_reuse(result, checked, spec, required, effective)
        if "resumed_from" in result:
            if kind not in TEST_KINDS or not details.get("reusable_result") or "test" in result.get("reused", {}):
                raise WorkspaceError("Invalid cross-run assertion for " + name)
            origin = read_json(verify_ref(ws, result["resumed_from"]))
            original = assertion_reuse.matching_assertion(
                ws, origin, required[name], details, spec, proposal["result_tree"], result,
                named_test_args(details, required[name]), test_results)
            if ("resumed_from" in original or original["log"]["sha256"] != result["log"]["sha256"]
                    or original["argv"] != result["argv"]):
                raise WorkspaceError("Resumed assertion does not match the executed check: " + name)
        checked[name] = result
        if kind in BUILD_KINDS:
            if "output" in details and result.get("build_outputs") != build_outputs(ws, directory, details["output"]):
                raise WorkspaceError("Archived build outputs differ or are unrecorded for " + name)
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
    verify_assembly_inputs(ws, proposal, required, receipt, spec)
    if "performance_policy" in proposal:
        from plan9_performance_gate import performance_selection

        verdict = performance_selection(ws, proposal, checks)
        if verdict["status"] == "fail" or receipt.get("performance_selection") != verdict:
            raise WorkspaceError("Performance selection did not pass revalidation for this exact delivery")
    elif "performance_selection" in receipt:
        raise WorkspaceError("Performance selection evidence requires a sealed policy")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Execute the checks and archive a verification receipt")
    for name in ("proposal", "spec", "output"):
        run.add_argument("--" + name, required=True)
    run.add_argument("--resume", help="Recover matching passed named assertions and formal entry benchmarks from this earlier receipt")
    reuse = commands.add_parser("check-existing", help="Revalidate a complete archived result without executing the suite")
    for name in ("proposal", "spec", "verification"):
        reuse.add_argument("--" + name, required=True)
    args = parser.parse_args()
    try:
        ws = Workspace(args.work_dir, args.repo)
        if args.command == "check-existing":
            from plan9_patch_gate import check_stage_five_proposal
            check_stage_five_proposal(ws, read_json(ws.path(args.proposal)))
            requested = read_json(ws.path(args.spec))
            archived = validate_receipt(ws, args.proposal, args.verification)
            if requested != read_json(verify_ref(ws, archived["spec"])):
                raise WorkspaceError("Requested verification spec differs from the archived run")
            print(json.dumps({"status": "pass", "verification": ws.relative(args.verification),
                              "archived_checks": len(archived["checks"])}))
            return 0
        from plan9_stage4 import require_current_protocol
        require_current_protocol(ws)
        result = verify(ws, args.proposal, args.spec, args.output, args.resume)
        print(json.dumps({"status": result["status"], "verification": ws.relative(args.output),
                          "evidence_dir": result["evidence_dir"]}, ensure_ascii=False))
        return 0 if result["status"] == "pass" else 1
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
