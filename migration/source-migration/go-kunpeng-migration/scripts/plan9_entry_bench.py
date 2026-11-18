#!/usr/bin/env python3
"""Compare ARM64 dispatch modes at the same Go business entry."""

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import subprocess
import sys
from time import monotonic

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_verify import (
    ENTRY_MODES, activation_event, arm64_binary, benchmark_samples, checked_same_entry, entry_spec,
    performance_summary,
)
from plan9_workspace import Workspace, ref, sha256_file, verify_ref, write_json


BENCHMARK = re.compile(r"^(Benchmark\S+)\s+\d+\s+([\d.]+)\s+ns/op\b")


def checked_package(root, name):
    path = (root / name).resolve(strict=True)
    if not path.is_dir() or not path.is_relative_to(root):
        raise ValueError("Package directory must be inside its project")
    return path


def execute(argv, cwd, env, log, timeout):
    start = monotonic()
    with log.open("w", encoding="utf-8") as out:
        result = subprocess.run(argv, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                                timeout=timeout, check=False)
    if result.returncode:
        raise ValueError(f"Command exited {result.returncode}: {log}")
    return {"argv": [str(arg) for arg in argv], "cwd": str(cwd), "log": str(log),
            "seconds": round(monotonic() - start, 6)}


def samples(path):
    found = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        match = BENCHMARK.match(line)
        if match:
            if found[match[1]]:
                raise ValueError(f"Duplicate benchmark sample {match[1]}: {path}")
            found[match[1]].append(float(match[2]))
    if not found:
        raise ValueError(f"No benchmark samples: {path}")
    return found


def compare_samples(results, count):
    comparable = set(results["off"])
    if not comparable or any(set(row) != comparable for row in results.values()):
        raise ValueError("Benchmark names differ between comparable variants")
    if any(len(values) != count for row in results.values() for values in row.values()):
        raise ValueError("A benchmark variant has an incomplete sample count")
    summary = {}
    for name in sorted(comparable):
        values = {label: median(data[name]) for label, data in results.items()}
        if any(value <= 0 for value in values.values()):
            raise ValueError("Cannot compare a nonpositive benchmark timer result")
        summary[name] = {"median_ns_op": values,
                         "on_vs_off_change_percent": round((values["on"] / values["off"] - 1) * 100, 2)}
        if "baseline" in values:
            summary[name]["on_vs_baseline_change_percent"] = round((values["on"] / values["baseline"] - 1) * 100, 2)
    return summary


def measure(args):
    if platform.system() != "Linux" or platform.machine() not in ("arm64", "aarch64"):
        raise ValueError("This command requires native Linux/arm64 execution")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", args.switch_env):
        raise ValueError("Expected a Go host dispatch environment variable")
    if not re.fullmatch(r"Test[A-Za-z_0-9]+", args.activation_test):
        raise ValueError("Pass the name of the host test asserting effective dispatch")
    if args.samples < 1 or args.timeout < 1:
        raise ValueError("Samples and timeout must be positive")
    roots = {"candidate": args.project_root.resolve(strict=True)}
    if args.baseline_project:
        roots["baseline"] = args.baseline_project.resolve(strict=True)
    output = args.output.resolve()
    if any(output.is_relative_to(root) for root in roots.values()):
        raise ValueError("Benchmark output must be outside each project tree")
    output.mkdir(parents=True, exist_ok=False)
    go = args.go.resolve(strict=True)
    env = {key: value for key, value in os.environ.items() if key not in {"GOROOT", args.switch_env}}
    env.update(GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local")
    go_version = subprocess.check_output([go, "version"], env=env, timeout=args.timeout,
                                         encoding="utf-8").strip()
    builds = {}
    binaries = {}
    for label, root in roots.items():
        cwd = checked_package(root, args.package)
        binary = output / (label + ".test")
        build = execute([go, "test", "-c", "-o", binary, *args.build_arg, "."],
                        cwd, env, output / ("build-" + label + ".log"), args.timeout)
        data = binary.read_bytes()
        if data[:6] != b"\x7fELF\x02\x01" or data[18:20] != b"\xb7\x00":
            raise ValueError("Expected a Linux/arm64 test binary")
        builds[label] = {**build, "binary": str(binary), "sha256": hashlib.sha256(data).hexdigest()}
        binaries[label] = (binary, cwd)

    modes = {"off": "0", "on": "1"}
    candidate, candidate_dir = binaries["candidate"]
    checks = {}
    for label, value in modes.items():
        log = output / ("activation-" + label + ".log")
        checks[label] = {**execute([candidate, "-test.v", "-test.run=^" + args.activation_test + "$"],
                                   candidate_dir, {**env, args.switch_env: value}, log, args.timeout),
                         "switch": value}
        if not re.search(r"^--- PASS: " + args.activation_test + r"\b", log.read_text(encoding="utf-8"), re.M):
            raise ValueError("The host activation test did not execute: " + str(log))

    variants = ["off", "on"] + (["baseline"] if "baseline" in binaries else [])
    observations = {label: defaultdict(list) for label in variants}
    runs = []
    for index in range(args.samples):
        # Alternate order while keeping the measurements on one machine serial.
        for label in (variants if index % 2 == 0 else reversed(variants)):
            binary, cwd = binaries["baseline"] if label == "baseline" else binaries["candidate"]
            run_env = dict(env)
            if label in modes:
                run_env[args.switch_env] = modes[label]
            log = output / f"{label}-{index + 1:03d}.log"
            command = [binary, "-test.run=^$", "-test.bench=" + args.benchmark, "-test.benchmem",
                       "-test.count=1", "-test.benchtime=" + args.benchtime]
            runs.append({"variant": label, "round": index + 1,
                         **execute(command, cwd, run_env, log, args.timeout)})
            for name, values in samples(log).items():
                observations[label][name].extend(values)
    comparison = compare_samples(observations, args.samples)
    for label in variants:
        raw = [Path(run["log"]).read_text(encoding="utf-8") for run in runs if run["variant"] == label]
        (output / (label + ".txt")).write_text("\n".join(raw), encoding="utf-8")
    report = {"status": "measured", "go_version": go_version, "switch_env": args.switch_env,
              "platform": {"node": platform.node(), "machine": platform.machine(), "release": platform.release()},
              "samples_per_variant": args.samples, "benchtime": args.benchtime,
              "analysis": "medians; use benchstat on the raw samples for significance",
              "builds": builds, "activation": checks, "runs": runs, "benchmarks": comparison}
    (output / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return {"status": "measured", "report": str(output / "result.json"), "benchmarks": comparison}


def selection_pattern(name):
    special = re.compile(r"[\\.+*?()|\[\]{}^$]")
    return "/".join("^" + special.sub(lambda match: "\\" + match[0], part) + "$"
                    for part in name.split("/"))


def prebuilt(args):
    host = {"system": platform.system(), "machine": platform.machine(),
            "node": platform.node(), "release": platform.release()}
    if host["system"] != "Linux" or host["machine"] not in ("arm64", "aarch64"):
        raise ValueError("This command requires native Linux/arm64 execution")
    if args.samples < 10 or args.timeout < 1:
        raise ValueError("Prebuilt comparisons require at least ten independent samples per mode")
    checkout = args.checkout or subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], text=True, timeout=args.timeout,
    ).strip()
    workspace = Workspace(args.work_dir, checkout)
    output = workspace.path(args.output)
    if output.is_relative_to(workspace.repo):
        raise ValueError("Keep benchmark results outside the verification checkout")
    output.mkdir(parents=True, exist_ok=True)
    spec_ref = ref(workspace, args.spec)
    spec = entry_spec(workspace, spec_ref)
    binary = workspace.path(args.binary)
    binary_ref = ref(workspace, binary)
    if not arm64_binary(binary):
        raise ValueError("Expected a prebuilt Linux/arm64 test binary")
    tree = workspace.tree(spec["result_tree"])
    if (workspace.git_bytes("diff", "--cached", "--name-only", tree, "--")
            or workspace.git_bytes("diff", "--name-only", "--")):
        raise ValueError("The benchmark checkout must be the frozen result tree")
    cwd = checked_package(workspace.repo, args.package)
    go = args.go.resolve(strict=True)
    benchstat = args.benchstat.resolve(strict=True)
    if sha256_file(benchstat) != args.benchstat_sha256 or not args.benchstat_version.strip():
        raise ValueError("Benchstat identity differs from its pinned executable or version")
    env = {key: value for key, value in workspace.env.items() if key not in {"GOROOT", spec["switch_env"]}}
    env.update(GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local")
    files = []

    def output_file(name):
        path = workspace.fresh_path(output / name)
        files.append(path)
        return path

    def exercise(workload, mode, command, name):
        fixture = verify_ref(workspace, workload["input"])
        current = {**env, spec["switch_env"]: mode["value"],
                   "PLAN9_ENTRY_WORKLOAD": workload["id"], "PLAN9_ENTRY_INPUT": str(fixture)}
        execute(command, cwd, current, output_file(name), args.timeout)
        return name

    measurements, records = [], []
    for workload in spec["workloads"]:
        group = workload["id"]
        modes = workload["modes"]
        activation = {}
        for label in ENTRY_MODES:
            mode = modes[label]
            command = [go, "tool", "test2json", "-p", args.package, binary, "-test.v",
                       "-test.count=1", "-test.run=" + selection_pattern(mode["test"])]
            name = exercise(workload, mode, command, f"{group}.{label}.activation.jsonl")
            activation_event(output / name, spec, workload, mode)
            activation[label] = name

        rounds, raw = [], {label: [] for label in ENTRY_MODES}
        for index in range(args.samples):
            for label in (ENTRY_MODES if index % 2 == 0 else ENTRY_MODES[::-1]):
                command = [binary, "-test.run=^$", "-test.bench=" + workload["selector"], "-test.benchmem",
                           "-test.count=1", "-test.benchtime=" + args.benchtime]
                name = exercise(workload, modes[label], command, f"{group}.{label}.{index + 1:03d}.log")
                timing = benchmark_samples(output / name, workload["benchmark"], only=True)
                if len(timing) != 1 or timing[0] <= 0:
                    raise ValueError(f"Expected one positive sample for {workload['benchmark']}: {name}")
                raw[label].append((output / name).read_text(encoding="utf-8"))
                rounds.append({"round": index + 1, "mode": label, "artifact": name})
        combined = {}
        for label in ENTRY_MODES:
            path = output_file(f"{group}.{label}.txt")
            path.write_text("\n".join(raw[label]), encoding="utf-8")
            combined[label] = path
        statistics = output_file(f"{group}.benchstat.txt")
        execute([benchstat, "-filter", ".unit:sec/op", combined["baseline"], combined["candidate"]],
                cwd, env, statistics, args.timeout)
        measurements.append({
            "entry": spec["entry"], "benchmark": workload["benchmark"], "conditions": workload["conditions"],
            "untraced": True, "candidate_samples": combined["candidate"].name,
            "baseline": {"kind": "same_entry", "identity": modes["baseline"]["route"],
                         "samples": combined["baseline"].name},
            "benchstat": {"artifact": statistics.name, "version": args.benchstat_version, "alpha": 0.05},
        })
        records.append({"id": group, "activation": activation, "rounds": rounds})
    summary = {key: spec[key] for key in ("check_id", "candidate_id", "revision", "result_tree", "entry",
                                         "function_id", "region_id", "template_id") if key in spec}
    summary.update(schema_version=1, kind="performance", binary_sha256=binary_ref["sha256"],
                   measurements=measurements, same_entry={
                       "binary": binary_ref, "spec": spec_ref, "host": host, "go_sha256": sha256_file(go),
                       "benchstat_sha256": args.benchstat_sha256,
                       "workloads": records, "artifacts": [ref(workspace, artifact) for artifact in files],
                   })
    checked_same_entry(workspace, summary, lambda name: output / name, binary=binary_ref)
    performance_summary(summary, lambda name: output / name)
    path = workspace.fresh_path(output / "entry-benchmark.json")
    write_json(path, summary)
    return {"status": "measured", "summary": ref(workspace, path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    if sys.argv[1:2] == ["prebuilt"]:
        parser.add_argument("--go", type=Path, required=True)
        parser.add_argument("--work-dir", type=Path, required=True)
        parser.add_argument("--checkout", type=Path)
        parser.add_argument("--binary", type=Path, required=True)
        parser.add_argument("--spec", type=Path, required=True)
        parser.add_argument("--benchstat", type=Path, required=True)
        parser.add_argument("--benchstat-sha256", required=True)
        parser.add_argument("--benchstat-version", required=True)
        parser.add_argument("--package", default=".")
        parser.add_argument("--samples", type=int, default=10)
        parser.add_argument("--benchtime", default="100ms")
        parser.add_argument("--timeout", type=int, default=120)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args(sys.argv[2:])
        try:
            print(json.dumps(prebuilt(args), indent=2))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            parser.exit(2, f"plan9_entry_bench: {error}\n")
        return 0
    parser.add_argument("--go", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--baseline-project", type=Path)
    parser.add_argument("--package", default=".")
    parser.add_argument("--build-arg", action="append", default=[])
    parser.add_argument("--switch-env", required=True)
    parser.add_argument("--activation-test", required=True)
    parser.add_argument("--benchmark", required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--benchtime", default="100ms")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(measure(args), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f"plan9_entry_bench: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
