#!/usr/bin/env python3
"""Measure the default ARM64 path or compare modes at the same Go business entry."""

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

import plan9_bench_reuse as bench_reuse
from plan9_verify import (
    ENTRY_IDENTITY, ENTRY_MODES, activation_event, arm64_binary, benchmark_samples,
    checked_default_entry, checked_same_entry, entry_spec, performance_summary, test_results,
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


def check_checkout(workspace, tree):
    workspace.tree(tree)
    if (workspace.git_bytes("diff", "--cached", "--name-only", tree, "--")
            or workspace.git_bytes("diff", "--name-only", "--")):
        raise ValueError("The benchmark checkout must be the frozen result tree")


def prebuilt(args):
    host = {"system": platform.system(), "machine": platform.machine(),
            "node": platform.node(), "release": platform.release()}
    if host["system"] != "Linux" or host["machine"] not in ("arm64", "aarch64"):
        raise ValueError("This command requires native Linux/arm64 execution")
    if args.samples < 10 or args.timeout < 1:
        raise ValueError("Prebuilt measurements require at least ten independent samples per mode")
    checkout = args.checkout or subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], text=True, timeout=args.timeout,
    ).strip()
    workspace = Workspace(args.work_dir, checkout)
    output = workspace.path(args.output)
    if output.is_relative_to(workspace.repo):
        raise ValueError("Keep benchmark results outside the verification checkout")
    spec_ref = ref(workspace, args.spec)
    spec = entry_spec(workspace, spec_ref)
    comparison = spec.get("comparison")
    default = spec.get("intent") == "default"
    binary = workspace.path(args.binary)
    binary_ref = ref(workspace, binary)
    if not arm64_binary(binary):
        raise ValueError("Expected a prebuilt Linux/arm64 test binary")
    check_checkout(workspace, spec["result_tree"])
    cwd = checked_package(workspace.repo, args.package)
    go = args.go.resolve(strict=True)
    go_sha256 = sha256_file(go)
    baselines = {}
    for workload in spec["workloads"]:
        if default and "baseline" in workload:
            baseline = workload["baseline"]
            baseline_workspace = Workspace(workspace.root, baseline.get("checkout", workspace.repo))
            if output.is_relative_to(baseline_workspace.repo):
                raise ValueError("Keep benchmark results outside the baseline checkout")
            check_checkout(baseline_workspace, baseline["tree"])
            baseline_binary = verify_ref(workspace, baseline["binary"])
            if not arm64_binary(baseline_binary):
                raise ValueError("Expected a prebuilt Linux/arm64 baseline binary")
            baselines[workload["id"]] = (baseline_workspace, baseline_binary)
    benchstat = None
    if not default or baselines:
        if args.benchstat is None or not args.benchstat_sha256 or not args.benchstat_version:
            raise ValueError("A paired comparison requires a pinned benchstat executable, digest and version")
        benchstat = args.benchstat.resolve(strict=True)
        if sha256_file(benchstat) != args.benchstat_sha256 or not args.benchstat_version.strip():
            raise ValueError("Benchstat identity differs from its pinned executable or version")
    output.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in workspace.env.items() if key not in {"GOROOT", spec["switch_env"]}}
    env.update(GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local")
    source = env.pop(bench_reuse.SOURCE, None)
    sampling_identity = bench_reuse.identity(env, workspace, args, binary_ref, spec_ref, go_sha256, benchstat)
    restored = bench_reuse.restore(workspace, source, sampling_identity, output, binary_ref)
    if restored:
        return restored
    files = []

    def output_file(name):
        path = workspace.fresh_path(output / name)
        files.append(path)
        return path

    def exercise(workload, mode, command, directory, name):
        fixture = verify_ref(workspace, workload["input"])
        current = {**env, "PLAN9_ENTRY_WORKLOAD": workload["id"], "PLAN9_ENTRY_INPUT": str(fixture)}
        if "value" in mode:
            current[spec["switch_env"]] = mode["value"]
        else:
            current.pop(spec["switch_env"], None)
        execute(command, directory, current, output_file(name), args.timeout)
        return name

    def test_command(executable, test):
        return [go, "tool", "test2json", "-p", args.package, executable, "-test.v", "-test.count=1",
                "-test.run=" + selection_pattern(test)]

    prepared = []
    for workload in spec["workloads"]:
        group = workload["id"]
        if default:
            modes = {"default": workload["default"]}
            if group in baselines:
                baseline = workload["baseline"]
                modes = {"baseline": {**baseline, "variant": baseline["identity"]}, **modes}
        else:
            modes = workload["modes"]
        labels = tuple(modes) if default else ENTRY_MODES
        locations = dict.fromkeys(labels, (binary, cwd))
        if group in baselines:
            baseline_workspace, baseline_binary = baselines[group]
            locations["baseline"] = (baseline_binary, checked_package(baseline_workspace.repo, args.package))
        activation = {}
        differential_tests = spec.get("differential_tests", [])
        differential = {}
        for label in labels:
            mode = modes[label]
            executable, directory = locations[label]
            if "test" in mode:
                name = exercise(workload, mode, test_command(executable, mode["test"]), directory,
                                f"{group}.{label}.activation.jsonl")
                options = {"switch_unset": "value" not in mode} if default else {}
                activation_event(output / name, spec, workload, mode, **options)
                activation[label] = name
            if differential_tests:
                differential[label] = {}
                for index, test in enumerate(differential_tests, 1):
                    if test == mode.get("test"):
                        differential[label][test] = activation[label]
                        continue
                    name = exercise(workload, mode, test_command(executable, test), directory,
                                    f"{group}.{label}.differential.{index:03d}.jsonl")
                    if not test_results(output / name, [test])[1]:
                        raise ValueError("Required comparison differential test did not pass: " + test)
                    differential[label][test] = name
        prepared.append((workload, modes, labels, locations, activation, differential))

    measurements, records = [], []
    for workload, modes, labels, locations, activation, differential in prepared:
        group = workload["id"]
        rounds, raw = [], {label: [] for label in labels}
        for index in range(args.samples):
            for label in (labels if index % 2 == 0 else labels[::-1]):
                executable, directory = locations[label]
                command = [executable, "-test.run=^$", "-test.bench=" + workload["selector"], "-test.benchmem",
                           "-test.count=1", "-test.benchtime=" + args.benchtime]
                name = exercise(workload, modes[label], command, directory, f"{group}.{label}.{index + 1:03d}.log")
                timing = benchmark_samples(output / name, workload["benchmark"], only=True)
                if len(timing) != 1 or timing[0] <= 0:
                    raise ValueError(f"Expected one positive sample for {workload['benchmark']}: {name}")
                raw[label].append((output / name).read_text(encoding="utf-8"))
                rounds.append({"round": index + 1, "mode": label, "artifact": name})
        combined = {}
        for label in labels:
            path = output_file(f"{group}.{label}.txt")
            path.write_text("\n".join(raw[label]), encoding="utf-8")
            combined[label] = path
        candidate = "default" if default else "candidate"
        measurement = {
            "entry": spec["entry"], "benchmark": workload["benchmark"], "conditions": workload["conditions"],
            "untraced": True, "candidate_samples": combined[candidate].name,
        }
        if "baseline" in combined:
            statistics = output_file(f"{group}.benchstat.txt")
            execute([benchstat, "-filter", ".unit:sec/op", combined["baseline"], combined[candidate]],
                    cwd, env, statistics, args.timeout)
            mode = modes["baseline"]
            measurement["baseline"] = {"kind": mode["kind"] if default else "same_entry",
                                       "identity": mode["variant" if default or comparison else "route"],
                                       "samples": combined["baseline"].name}
            measurement["benchstat"] = {"artifact": statistics.name, "version": args.benchstat_version, "alpha": 0.05}
        else:
            measurement["baseline"] = {"kind": "absolute", "reason": "No comparable baseline was declared for this workload"}
        if default or comparison:
            measurement["candidate_variant"] = modes[candidate]["variant"]
        measurements.append(measurement)
        record = {"id": group, "activation": activation["default"] if default else activation, "rounds": rounds}
        if default and "baseline" in activation:
            record["baseline_activation"] = activation["baseline"]
        if differential:
            record["differential"] = differential
        records.append(record)
    check_checkout(workspace, spec["result_tree"])
    for workload in spec["workloads"]:
        if workload["id"] in baselines:
            baseline = workload["baseline"]
            check_checkout(baselines[workload["id"]][0], baseline["tree"])
            verify_ref(workspace, baseline["binary"])
    if sha256_file(go) != go_sha256 or (benchstat and sha256_file(benchstat) != args.benchstat_sha256):
        raise ValueError("A benchmark tool changed during the measurement")
    summary = {key: spec[key] for key in (*ENTRY_IDENTITY, "comparison", "intent") if key in spec}
    summary.update(schema_version=1, kind="performance", binary_sha256=binary_ref["sha256"], measurements=measurements)
    if sampling_identity:
        summary["sampling_identity"] = sampling_identity
    receipt = {"binary": binary_ref, "spec": spec_ref, "host": host, "go_sha256": go_sha256,
               "workloads": records, "artifacts": [ref(workspace, artifact) for artifact in files]}
    if benchstat:
        receipt["benchstat_sha256"] = args.benchstat_sha256
    if default or comparison:
        receipt["sampling"] = {"samples": args.samples, "benchtime": args.benchtime}
    if default:
        receipt.update(switch_env=spec["switch_env"], switch_unset=True)
        summary["default_entry"] = receipt
        checked_default_entry(workspace, summary, lambda name: output / name, binary=binary_ref)
    else:
        summary["same_entry"] = receipt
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
        parser.add_argument("--benchstat", type=Path)
        parser.add_argument("--benchstat-sha256")
        parser.add_argument("--benchstat-version")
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
