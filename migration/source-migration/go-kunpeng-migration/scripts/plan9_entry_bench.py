#!/usr/bin/env python3
"""Compare a switched SVE entry on native arm64, reusing each test binary."""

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
