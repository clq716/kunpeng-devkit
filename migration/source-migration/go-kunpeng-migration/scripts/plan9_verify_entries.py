#!/usr/bin/env python3
"""Run functional checks on migrated entries and compare only installed operator variants."""

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True

try:
    from migration_workspace import EXCLUDED_DIRS
except ImportError:  # standalone use without the workspace helper on sys.path
    EXCLUDED_DIRS = frozenset({".git", ".dsh", "__pycache__", "node_modules", ".venv", "venv"})

NAME = re.compile(r"[A-Za-z0-9_.-]+")
TEST = re.compile(r"Test[A-Z0-9_]\w*(?:/[\w.-]+)*")
BENCH = re.compile(r"Benchmark[A-Z0-9_]\w*(?:/[\w.=-]+)*")
RESULT = re.compile(r"^(Benchmark\S+?)(?:-\d+)?\s+\d+\s+([\d.eE+-]+)\s+ns/op(?:\s|$)")
NOISE_BAND = 0.03
ABS_NOISE_FLOOR_NS = 2.0
TIERS = ("scalar", "neon", "sve")
SPEC_NAME = "entries.json"
BASELINE_ID = "go-base"
CANDIDATE_SUFFIXES = (".s", ".S", ".go")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def inside(root, name):
    target = (root / name).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"{name} escapes {root}")
    return target


def check(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_variant(root, entry, row, baseline=False):
    tree = (root / row["tree"]).resolve(strict=True)
    package = inside(tree, entry["package_dir"])
    options = row.get("tags", [])
    check(
        isinstance(options, list)
        and all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.]+", s) for s in options),
        "Invalid Go build tag",
    )
    trace_tags = row.get("dispatch_tags", [])
    check(
        isinstance(trace_tags, list)
        and all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_.]+", t) for t in trace_tags),
        "Invalid dispatch-only Go build tag",
    )
    args = ["-tags=" + ",".join(options)] if options else []
    variant = dict(
        id=row["id"],
        package=package,
        flags=args,
        tests=row.get("dispatch_tests", []),
        migration="baseline" if baseline else row.get("migration"),
        tier=None if baseline else row.get("tier"),
    )
    variant["dispatch_flags"] = (
        ["-tags=" + ",".join(dict.fromkeys(options + trace_tags))] if options or trace_tags else []
    )
    check(NAME.fullmatch(variant["id"]), "Invalid candidate ID")
    check(
        variant["tier"] in (None, *TIERS),
        f"Invalid tier for candidate {variant['id']}: {variant['tier']!r} (use {'|'.join(TIERS)})",
    )
    check(
        baseline
        or row.get("migration")
        in ("compatibility", "unapplied", "asm2arm", "c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized", "avo"),
        "Specify a valid migration route",
    )
    # Opt into same-entry performance comparison for assembly/generator candidates.
    perf_route = row.get("migration") in ("asm2arm", "c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized", "avo")
    variant["perf_opt_in"] = (row.get("perf") is True) or (perf_route and row.get("perf") is not False)
    if variant["perf_opt_in"]:
        check(not baseline, "The baseline row does not declare perf")
    return variant


def prepare(root, spec):
    check(spec.get("schema_version") == 1, "Unsupported verification schema")
    entries = []
    seen = set()
    for e in spec["entries"]:
        key = e["package_dir"], e["entry"]
        check(key not in seen and e["entry"].strip(), "Use one record per package and real entry")
        seen.add(key)
        variants = [load_variant(root, e, v) for v in e["candidates"]]
        check(variants and len({v["id"] for v in variants}) == len(variants), "Missing or repeated candidate")
        perf = [v["id"] for v in variants if v.get("perf_opt_in")]
        base = load_variant(root, e, e["baseline"], True) if perf else None
        check(not base or base["id"] not in {v["id"] for v in variants}, "Baseline and candidate IDs collide")
        check(
            isinstance(e["tests"], list)
            and e["tests"]
            and all(
                TEST.fullmatch(t)
                for t in e["tests"] + [t for v in variants + ([base] if base else []) for t in v["tests"]]
            ),
            "Provide actual named functional tests",
        )
        benches = e.get("benchmarks", []) if perf else []
        check(
            not perf
            or (benches and len(benches) == len(set(benches)) and all(BENCH.fullmatch(b) for b in benches)),
            "Performance-compared variants require named entry benchmarks",
        )
        entries.append(
            dict(
                entry=e["entry"],
                package_dir=e["package_dir"],
                baseline=base,
                candidates=variants,
                tests=e["tests"],
                benchmarks=benches,
                performance=perf,
            )
        )
    return entries


def _build_env(extra_env=None, gocache=None):
    if not extra_env and not gocache:
        return None
    env = dict(os.environ)
    if gocache:
        Path(gocache).mkdir(parents=True, exist_ok=True)
        env["GOCACHE"] = str(gocache)
    if extra_env:
        env.update(extra_env)
    return env


def _infer_gocache(output_path):
    if not output_path:
        return None
    resolved = Path(output_path).resolve()
    for parent in resolved.parents:
        if (parent / "build").is_dir() or parent.name == "build":
            bdir = parent if parent.name == "build" else (parent / "build")
            return bdir / "gocache"
    return None


def _pkg_source_digest(package_dir):
    h = hashlib.sha256()
    pkg_dir = Path(package_dir)
    for fn in sorted(os.listdir(pkg_dir)):
        if not fn.endswith((".go", ".s", ".S", ".h", ".c", ".cc", ".cpp")) and fn not in ("go.mod", "go.sum"):
            continue
        p = pkg_dir / fn
        if p.is_file() and not p.is_symlink():
            h.update(fn.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    # Include ancestor go.mod if present above the package inside the same worker tree
    for parent in pkg_dir.parents:
        gm = parent / "go.mod"
        if gm.is_file():
            h.update(b"go.mod\0")
            h.update(gm.read_bytes())
            break
    return h.hexdigest()


def compile_test_binary(go, variant, flags, out_bin, log_path, extra_env=None, gocache=None, compiled_cache=None):
    key = (str(Path(variant["package"]).resolve()), tuple(flags))
    if compiled_cache is not None and key in compiled_cache:
        cached = compiled_cache[key]
        if Path(cached).is_file():
            return cached
    out_bin = Path(out_bin)
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    argv = [go, "test", *flags, "-c", "-o", str(out_bin), "."]
    env = _build_env(extra_env=extra_env, gocache=gocache)
    result = subprocess.run(argv, cwd=variant["package"], env=env, capture_output=True, text=True)
    if result.returncode != 0 or not out_bin.is_file():
        log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
        check(False, f"go test -c failed; see {log_path}")
    if compiled_cache is not None:
        compiled_cache[key] = str(out_bin)
    return str(out_bin)


def _run_test_bin(bin_path, package_dir, args, log_path, extra_env=None, timeout=None):
    env = _build_env(extra_env=extra_env)
    try:
        result = subprocess.run(
            [str(bin_path), *args], cwd=package_dir, env=env, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        log_path.write_text(f"{bin_path} {' '.join(args)} timed out after {timeout}s\n", encoding="utf-8")
        check(False, f"test binary timed out after {timeout}s; see {log_path}")
    log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    check(result.returncode == 0, f"compiled test failed; see {log_path}")
    return result.stdout


def functional(
    go,
    variant,
    names,
    directory,
    records,
    test_cache=None,
    compiled_cache=None,
    bin_dir=None,
    extra_env=None,
    gocache=None,
):
    tasks = [(n, variant["flags"]) for n in dict.fromkeys(names)]
    for n in dict.fromkeys(variant["tests"]):
        task = (n, variant["dispatch_flags"])
        if task not in tasks:
            tasks.append(task)

    pkg_digest = _pkg_source_digest(variant["package"]) if test_cache is not None else ""
    by_flags = defaultdict(list)
    for name, flags in tasks:
        by_flags[tuple(flags)].append(name)

    test_idx = 0
    for ftuple, flag_names in by_flags.items():
        flags = list(ftuple)
        uncached = []
        for name in flag_names:
            ck = f"{variant['id']}|{pkg_digest}|{','.join(flags)}|{name}"
            if test_cache is not None and isinstance(test_cache.get(ck), dict) and test_cache[ck].get("status") == "passed":
                records.append({
                    "test": name,
                    "dispatch": name in variant["tests"] and flags == variant["dispatch_flags"],
                    "flags": flags,
                    "log": "cached",
                    "status": "passed",
                    "cached": True,
                })
            else:
                uncached.append(name)

        if not uncached:
            continue

        compile_log = directory / f"{variant['id']}-compile-{test_idx}.log"
        bin_base = Path(bin_dir) if bin_dir else directory
        bin_path = compile_test_binary(
            go, variant, flags,
            bin_base / f"{_slug(variant['id'])}_{abs(hash(ftuple)) & 0xffffffff}.test",
            compile_log,
            extra_env=extra_env, gocache=gocache, compiled_cache=compiled_cache,
        )

        # Top-level tests (no '/') can execute in a single compiled-binary batch when regex fits.
        top_level = [n for n in uncached if "/" not in n]
        subtests = [n for n in uncached if "/" in n]

        def _record_and_run_single(tname, idx):
            pattern = "/".join("^" + re.escape(s) + "$" for s in tname.split("/"))
            log = directory / f"{variant['id']}-test-{idx}.log"
            item = {
                "test": tname,
                "dispatch": tname in variant["tests"] and flags == variant["dispatch_flags"],
                "flags": flags,
                "log": str(log),
                "status": "failed",
            }
            records.append(item)
            output = _run_test_bin(
                bin_path, variant["package"], ["-test.v", "-test.count=1", "-test.run", pattern],
                log, extra_env=extra_env, timeout=600,
            )
            check(
                bool(re.search(rf"(?m)^\s*---\s+PASS:\s+{re.escape(tname)}\s+\(", output)),
                f"Required test did not run to completion: {tname}; see {log}",
            )
            item["status"] = "passed"
            if test_cache is not None:
                ck = f"{variant['id']}|{pkg_digest}|{','.join(flags)}|{tname}"
                test_cache[ck] = {"variant": variant["id"], "status": "passed", "test": tname}

        if top_level:
            batch_pattern = "^(" + "|".join(re.escape(n) for n in top_level) + ")$"
            batch_ran = False
            if len(batch_pattern) <= 8000:
                log = directory / f"{variant['id']}-test-batch-{test_idx}.log"
                test_idx += 1
                try:
                    output = _run_test_bin(
                        bin_path, variant["package"],
                        ["-test.v", "-test.count=1", "-test.run", batch_pattern],
                        log, extra_env=extra_env, timeout=600,
                    )
                    if all(re.search(rf"(?m)^\s*---\s+PASS:\s+{re.escape(n)}\s+\(", output) for n in top_level):
                        batch_ran = True
                        for tname in top_level:
                            records.append({
                                "test": tname,
                                "dispatch": tname in variant["tests"] and flags == variant["dispatch_flags"],
                                "flags": flags,
                                "log": str(log),
                                "status": "passed",
                            })
                            if test_cache is not None:
                                ck = f"{variant['id']}|{pkg_digest}|{','.join(flags)}|{tname}"
                                test_cache[ck] = {"variant": variant["id"], "status": "passed", "test": tname}
                except ValueError:
                    pass
            if not batch_ran:
                for tname in top_level:
                    _record_and_run_single(tname, test_idx)
                    test_idx += 1

        for tname in subtests:
            _record_and_run_single(tname, test_idx)
            test_idx += 1


def benchmark_groups(names):
    # Go matches each slash-delimited component separately. Combine siblings
    # only, so two unrelated paths never turn into a cross-product of workloads.
    selected = set(names)
    groups = defaultdict(list)
    for name in names:
        parts = name.split("/")
        if any("/".join(parts[:i]) in selected for i in range(1, len(parts))):
            continue
        groups[tuple(parts[:-1])].append(parts[-1])
    for parent, children in groups.items():
        prefix = ["^" + re.escape(s) + "$" for s in parent]
        leaf = "^(" + "|".join(re.escape(s) for s in children) + ")$"
        yield "/".join([*prefix, leaf]), ["/".join([*parent, child]) for child in children]


def measure(variant, names, path, logs=None, benchtime=None, extra_env=None, test_bin=None):
    check(bool(test_bin), "measure requires a compiled test binary")
    values = {}
    groups = list(benchmark_groups(names))
    for index, (pattern, expected) in enumerate(groups):
        log = path if len(groups) == 1 else path.with_name(f"{path.stem}-group-{index}{path.suffix}")
        if logs is not None:
            logs.append(str(log))
        args = ["-test.run", "^$", "-test.bench", pattern, "-test.count=1"]
        if benchtime:
            args.extend(["-test.benchtime", str(benchtime)])
        output = _run_test_bin(test_bin, variant["package"], args, log, extra_env=extra_env)
        observed = set()
        for line in output.splitlines():
            hit = RESULT.match(line.strip())
            if hit:
                # GOMAXPROCS=1 omits the CPU suffix. Preserve an explicitly
                # selected workload that itself ends in a dash and digits.
                raw_name = line.split()[0]
                name = raw_name if raw_name in names else hit[1]
                chosen = [n for n in expected if name == n or name.startswith(n + "/")]
                check(len(chosen) == 1, f"Unexpected benchmark workload {name} in {log}")
                check(name not in values and float(hit[2]) > 0, f"Ambiguous/zero benchmark metric: {line}")
                observed.update(chosen)
                values[name] = float(hit[2])
        check(observed == set(expected), f"Missing named benchmarks in {log}")
    check(
        all(any(k == n or k.startswith(n + "/") for k in values) for n in names),
        f"A selected workload did not produce a measurement in {path}",
    )
    return values


def _stratified_sample_list(matched_names, max_workloads):
    """Deterministically sample expanded benchmark names by prefix family (first/mid/tail per family)."""
    ordered = list(dict.fromkeys(matched_names))
    if max_workloads <= 0 or len(ordered) <= max_workloads:
        return ordered
    families = defaultdict(list)
    for name in ordered:
        fam = name.split("/", 1)[0]
        families[fam].append(name)
    fam_keys = list(families.keys())
    if len(fam_keys) >= max_workloads:
        step = len(fam_keys) / float(max_workloads)
        return [families[fam_keys[int(i * step)]][0] for i in range(max_workloads)]
    chosen = []
    chosen_set = set()
    # Pass 1: anchor each family's smallest & largest
    for fam in fam_keys:
        items = families[fam]
        for idx in (0, len(items) - 1):
            nm = items[idx]
            if nm not in chosen_set and len(chosen) < max_workloads:
                chosen.append(nm)
                chosen_set.add(nm)
    # Pass 2: evenly fill remaining quota proportionally
    remaining = max_workloads - len(chosen)
    if remaining > 0:
        pool = [n for n in ordered if n not in chosen_set]
        if len(pool) <= remaining:
            chosen.extend(pool)
        else:
            step = len(pool) / float(remaining)
            for i in range(remaining):
                nm = pool[min(len(pool) - 1, int(i * step + step * 0.5))]
                if nm not in chosen_set:
                    chosen.append(nm)
                    chosen_set.add(nm)
    return [n for n in ordered if n in chosen_set][:max_workloads]


def _resolve_sampled_benchmarks(go, variant, names, max_workloads, extra_env=None, test_bin=None, gocache=None):
    if not names or not max_workloads or max_workloads <= 0:
        return list(names), None
    expanded = []
    env = _build_env(extra_env=extra_env, gocache=gocache)
    for pattern, _ in benchmark_groups(names):
        cmd = (
            [str(test_bin), "-test.run", "^$", "-test.list", pattern]
            if test_bin
            else [go, "test", *variant["flags"], "-run", "^$", "-list", pattern, "."]
        )
        res = subprocess.run(
            cmd,
            cwd=variant["package"], env=env, capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            return list(names), None
        for ln in (res.stdout or "").splitlines():
            s = ln.strip()
            if s.startswith("Benchmark") and s != "Benchmark":
                expanded.append(s)
    if len(expanded) <= max_workloads:
        return list(names), {"total": len(expanded), "selected": len(expanded), "sampled": False}
    sampled = _stratified_sample_list(expanded, max_workloads)
    return sampled, {"total": len(expanded), "selected": len(sampled), "sampled": True}


def _collect_perf_stat(go, variant, names, benchtime, extra_env=None, test_bin=None, gocache=None):
    perf_bin = shutil.which("perf")
    if not perf_bin or not names:
        return None
    sample_names = _stratified_sample_list(names, 4)
    pattern = "^(" + "|".join(re.escape(s) for s in sample_names) + ")$"
    bt = str(benchtime or "100ms")
    env = _build_env(extra_env=extra_env, gocache=gocache)
    tail_cmd = (
        [str(test_bin), "-test.run", "^$", "-test.bench", pattern, "-test.benchtime", bt, "-test.count=1"]
        if test_bin
        else [go, "test", *variant["flags"], "-run", "^$", "-bench", pattern, "-benchtime", bt, "-count=1", "."]
    )
    cmd = [
        perf_bin, "stat", "-x,", "-e", "cycles,instructions,L1-icache-load-misses,branch-misses",
        *tail_cmd,
    ]
    try:
        proc = subprocess.run(cmd, cwd=variant["package"], env=env, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    metrics = {}
    for ln in (proc.stderr or "").splitlines():
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) >= 3 and cols[0] and cols[0][0].isdigit():
            try:
                metrics[cols[2]] = float(cols[0])
            except ValueError:
                pass
    if not metrics:
        return None
    if metrics.get("cycles"):
        if "instructions" in metrics:
            metrics["ipc"] = round(metrics["instructions"] / metrics["cycles"], 3)
    return metrics


def _student_t_two_sided_p(t_abs, df):
    t_abs = abs(float(t_abs))
    if df <= 0 or math.isnan(t_abs):
        return 1.0
    if t_abs == 0.0:
        return 1.0
    if math.isinf(t_abs) or t_abs >= 100.0:
        return 0.0
    if df == 1:
        return max(0.0, min(1.0, 1.0 - (2.0 / math.pi) * math.atan(t_abs)))
    if df == 2:
        return max(0.0, min(1.0, 1.0 - t_abs / math.sqrt(t_abs * t_abs + 2.0)))
    log_c = math.lgamma(0.5 * (df + 1.0)) - math.lgamma(0.5 * df) - 0.5 * math.log(df * math.pi)

    def pdf(x):
        return math.exp(log_c - 0.5 * (df + 1.0) * math.log1p((x * x) / df))

    n = 120
    h = t_abs / n
    total = pdf(0.0) + pdf(t_abs) + sum((4.0 if k % 2 == 1 else 2.0) * pdf(k * h) for k in range(1, n))
    cdf_half = total * (h / 3.0)
    return max(0.0, min(1.0, 1.0 - 2.0 * cdf_half))


def compare(left, right, screen_mode=False):
    """Paired sign + log-ratio Student-t test with 3% / 2ns practical noise floor."""
    keys = set(left[0])
    check(all(set(row) == keys for row in left + right), "Benchmark workloads changed during comparison")
    results = {}
    for key in sorted(keys):
        ratios = [r[key] / l[key] for l, r in zip(left, right)]
        wins, losses = sum(x < 1 for x in ratios), sum(x > 1 for x in ratios)
        pairs = wins + losses
        p_sign = min(1.0, 2 * sum(math.comb(pairs, i) for i in range(min(wins, losses) + 1)) / 2**pairs)
        med_base = statistics.median(x[key] for x in left)
        med_cand = statistics.median(x[key] for x in right)
        med_ratio = statistics.median(ratios)
        abs_delta = med_cand - med_base

        logs = [math.log(max(x, 1e-12)) for x in ratios]
        if len(logs) >= 2:
            mu = statistics.mean(logs)
            sd = statistics.stdev(logs)
            if abs(mu) <= 1e-12:
                p_t = 1.0
            elif sd <= 1e-12:
                p_t = 0.0
            else:
                t_stat = abs(mu) / (sd / math.sqrt(len(logs)))
                p_t = _student_t_two_sided_p(t_stat, len(logs) - 1)
        else:
            p_t = 1.0

        within_noise = False
        if screen_mode:
            p = min(p_sign, p_t)
            if wins >= losses and med_ratio < (1.0 - NOISE_BAND) and (abs_delta < -ABS_NOISE_FLOOR_NS or med_ratio <= 0.90):
                effect = "faster"
            elif losses >= wins and med_ratio > (1.0 + NOISE_BAND) and abs_delta > ABS_NOISE_FLOOR_NS:
                effect = "slower"
            else:
                effect = "unclear"
        else:
            p = (
                min(p_sign, p_t)
                if (wins == pairs or losses == pairs or (pairs >= 4 and abs(med_ratio - 1.0) > NOISE_BAND))
                else p_sign
            )
            significant = (
                (p_sign < 0.05)
                or (pairs >= 3 and (wins == pairs or losses == pairs) and p_t < 0.05)
                or (pairs >= 4 and p_t < 0.05 and abs(med_ratio - 1.0) > NOISE_BAND)
            )
            if significant and med_ratio < 1.0 and wins > losses:
                effect = "faster"
            elif significant and med_ratio > (1.0 + NOISE_BAND) and abs_delta > ABS_NOISE_FLOOR_NS and losses > wins:
                effect = "slower"
            elif significant:
                effect = "unclear"
                within_noise = True
            else:
                effect = "unclear"

        row = {
            "median_baseline_ns": med_base,
            "median_candidate_ns": med_cand,
            "paired_median_ratio": med_ratio,
            "abs_delta_ns": round(abs_delta, 4),
            "p": p,
            "effect": effect,
        }
        if within_noise:
            row["within_noise"] = True
        results[key] = row
    return results


def _is_material_regression(entry):
    if entry.get("effect") != "slower":
        return False
    med_base = float(entry.get("median_baseline_ns", 0.0) or 0.0)
    med_cand = float(entry.get("median_candidate_ns", 0.0) or 0.0)
    ratio = float(entry.get("paired_median_ratio", 1.0) or 1.0)
    abs_delta = entry.get("abs_delta_ns")
    if abs_delta is None:
        abs_delta = med_cand - med_base
    return ratio > (1.0 + NOISE_BAND) and float(abs_delta) > ABS_NOISE_FLOOR_NS


def evaluate_candidate(results):
    """Select candidate on strict win or decisive geomean win with isolated micro-input outliers."""
    if not results:
        return False, "no_measurements", 1.0, []
    ratios = [float(x["paired_median_ratio"]) for x in results.values()]
    gm = _geomean(ratios)
    faster = [k for k, x in results.items() if x.get("effect") == "faster"]
    slower = sorted(k for k, x in results.items() if _is_material_regression(x))
    n = len(results)
    if faster and not slower and gm < 1.0:
        return True, "strict_win", gm, []
    if n >= 4 and gm <= 0.90 and len(faster) >= math.ceil(0.75 * n) and 0 < len(slower) <= max(1, n // 10):
        base_medians = [float(x.get("median_baseline_ns", 0.0) or 0.0) for x in results.values()]
        suite_med = statistics.median(base_medians) if base_medians else 0.0
        if suite_med > 0 and all(float(results[k].get("median_baseline_ns", 0.0) or 0.0) <= 0.25 * suite_med for k in slower):
            return True, "geomean_win_with_micro_outlier", gm, slower
    return False, "rejected", gm, slower


def dominates(results):
    return evaluate_candidate(results)[0]


def vector_evidence(data, winner, candidates):
    """Head-to-head results of a scalar winner against every measured neon/sve candidate."""
    evidence = {}
    for variant in candidates:
        if variant["id"] == winner or variant.get("tier") not in ("neon", "sve"):
            continue
        diffs = compare(data[variant["id"]], data[winner])  # right side is the scalar winner
        evidence[variant["id"]] = {
            "tier": variant["tier"],
            "geomean_scalar_over_vector": round(_geomean([d["paired_median_ratio"] for d in diffs.values()]), 4),
            "scalar_dominates": dominates(diffs),
        }
    return evidence


def _geomean(values):
    if not values:
        return 1.0
    return math.exp(sum(math.log(max(v, 1e-9)) for v in values) / len(values))


def _evaluate_adaptive_stop(data, base_id, candidate_ids, big_win=False):
    """Check whether all candidates are settled by geomean win or regression."""
    win_cands = []
    reg_cands = []
    for cid in candidate_ids:
        diffs = compare(data[base_id], data[cid], screen_mode=big_win)
        ratios = [d["paired_median_ratio"] for d in diffs.values()]
        if not ratios:
            return None
        gm = _geomean(ratios)
        if big_win and gm <= 0.85 and max(ratios) <= 0.95:
            win_cands.append(cid)
        elif (not big_win) and gm <= 0.85 and max(ratios) <= 1.00:
            win_cands.append(cid)
        elif gm >= 1.05:
            reg_cands.append(cid)
    total = len(candidate_ids)
    if reg_cands and len(reg_cands) == total:
        return "decisive_regression"
    if win_cands and (len(win_cands) + len(reg_cands) == total):
        return "decisive_win"
    return None


def verify(
    go,
    entry,
    directory,
    rounds,
    adaptive=False,
    budget_s=None,
    test_cache=None,
    benchtime=None,
    gomaxprocs=None,
    screen_mode=False,
    max_workloads=None,
    perf_stat=False,
    compiled_cache=None,
    bin_dir=None,
    gocache=None,
):
    directory.mkdir()
    base, candidates = entry["baseline"], entry["candidates"]
    tested = {}
    outcome = {
        "entry": entry["entry"],
        "package_dir": entry["package_dir"],
        "logs": str(directory),
        "baseline": base["id"] if base else None,
        "selected": None,
        "variants": tested,
    }
    if entry.get("promoted_from_screen"):
        outcome["promoted_from_screen"] = list(entry["promoted_from_screen"])
    variants = ([base] if base else []) + candidates
    for v in variants:
        row = {
            k: v[k]
            for k in ("migration", "features", "tier")
            if k in v
        }
        tested[v["id"]] = row
        row.update(tests=[], benchmark_logs=[])
        row["performance"] = "待验证" if v is base or v["id"] in entry["performance"] else "无需性能测试"
        try:
            functional(
                go, v, entry["tests"], directory, row["tests"],
                test_cache=test_cache,
                compiled_cache=compiled_cache, bin_dir=bin_dir,
                gocache=gocache,
            )
            row["functional"] = "passed"
        except (ValueError, OSError) as exc:
            row.update(functional="failed", reason=str(exc))
    if not base or tested[base["id"]]["functional"] != "passed":
        return outcome
    active = [base] + [
        v for v in candidates if v["id"] in entry["performance"] and tested[v["id"]]["functional"] == "passed"
    ]
    if len(active) == 1:
        return outcome
    data = defaultdict(list)
    extra_env = {"GOMAXPROCS": str(gomaxprocs)} if gomaxprocs else None
    bin_base = Path(bin_dir) if bin_dir else directory
    test_bins = {}
    for v in active:
        ft = tuple(v["flags"])
        test_bins[v["id"]] = compile_test_binary(
            go, v, v["flags"],
            bin_base / f"{_slug(v['id'])}_{abs(hash(ft)) & 0xffffffff}.test",
            directory / f"{v['id']}-bench-compile.log",
            extra_env=extra_env, gocache=gocache, compiled_cache=compiled_cache,
        )
    selected_benchmarks, sample_meta = _resolve_sampled_benchmarks(
        go, base, entry["benchmarks"], max_workloads,
        extra_env=extra_env, test_bin=test_bins.get(base["id"]), gocache=gocache,
    )
    if sample_meta is not None:
        outcome["sampled_workloads"] = sample_meta
    try:
        started = time.monotonic()
        i = 0
        while i < rounds:
            order = active[i % len(active) :] + active[: i % len(active)]
            for v in order:
                data[v["id"]].append(
                    measure(
                        v,
                        selected_benchmarks,
                        directory / f"{v['id']}-bench-{i}.txt",
                        tested[v["id"]]["benchmark_logs"],
                        benchtime=benchtime,
                        extra_env=extra_env,
                        test_bin=test_bins.get(v["id"]),
                    )
                )
            i += 1
            stop_from = 2 if screen_mode else 3
            if adaptive and i >= stop_from:
                reason = _evaluate_adaptive_stop(
                    data, base["id"], [c["id"] for c in active[1:]], big_win=screen_mode
                )
                if reason:
                    outcome["adaptive_stopped"] = {"after_rounds": i, "reason": reason}
                    break
            # Wall-clock budget: degrade gracefully (halve remaining rounds ->
            # stop entirely) rather than running past the declared budget.
            if budget_s is not None and budget_s > 0:
                elapsed = time.monotonic() - started
                if elapsed > budget_s * 0.7 and i < rounds:
                    rounds = max(i + 1, (i + rounds) // 2)
                    outcome.setdefault("budget_degraded", []).append(f"halved_to_{rounds}")
                if elapsed > budget_s:
                    outcome["budget_exhausted"] = {"after_rounds": i, "elapsed_s": round(elapsed, 1)}
                    break
        outcome["rounds_run"] = i
        outcome["elapsed_s"] = round(time.monotonic() - started, 1)
        contenders = []
        cand_evals = {}
        for v in active[1:]:
            ident = v["id"]
            differences = compare(data[base["id"]], data[ident], screen_mode=screen_mode)
            accepted, sel_reason, gm, micro_regs = evaluate_candidate(differences)
            cand_evals[ident] = (gm, sel_reason, micro_regs)
            tested[ident].update(
                performance="已测未采用",
                geomean_ratio=round(gm, 4),
                selection_reason=sel_reason,
                measurements=differences,
            )
            if micro_regs:
                tested[ident]["micro_regressions"] = micro_regs
            if accepted:
                contenders.append(ident)
        winner = base["id"]
        if contenders:
            contenders.sort(key=lambda cid: cand_evals[cid][0])
            winner = contenders[0]
            for ident in contenders[1:]:
                if dominates(compare(data[winner], data[ident], screen_mode=screen_mode)):
                    winner = ident
            outcome["selection_reason"] = cand_evals[winner][1]
            if cand_evals[winner][2]:
                outcome["micro_regressions"] = cand_evals[winner][2]
        tested[base["id"]]["performance"] = "已采用" if winner == base["id"] else "已测未采用"
        tested[winner]["performance"] = "已采用"
        outcome["selected"] = winner
        outcome["selected_tier"] = tested[winner].get("tier")
        if winner != base["id"] and tested[winner].get("tier") == "scalar":
            # Scalar tier won: keep head-to-head evidence against every measured vector tier.
            evidence = vector_evidence(data, winner, active[1:])
            if evidence:
                outcome["vector_vs_winner"] = evidence
        if perf_stat:
            ps = {}
            for pv in dict.fromkeys((base["id"], winner)):
                vobj = next((x for x in active if x["id"] == pv), None)
                if vobj:
                    st = _collect_perf_stat(
                        go, vobj, selected_benchmarks, benchtime,
                        extra_env=extra_env, test_bin=test_bins.get(pv), gocache=gocache,
                    )
                    if st is not None:
                        ps[pv] = st
            if ps:
                outcome["perf_stat"] = ps
        # Note: functional() already persisted passed test keys into test_cache.
    except (ValueError, OSError) as exc:
        outcome["reason"] = str(exc)
        for v in active:
            tested[v["id"]]["performance"] = "待验证"
    return outcome


def line(values):
    return (
        "| " + " | ".join(str(v or "—").replace("|", "&#124;").replace("\n", " ") for v in values) + " |"
    )


MODE_DEFAULTS = {
    "screen": {"rounds": 3, "benchtime": "50ms", "budget": 30.0, "min_rounds": 2, "max_rounds": 20, "max_workloads": 6},
    "final": {"rounds": 3, "benchtime": "50ms", "budget": 45.0, "min_rounds": 2, "max_rounds": 30, "max_workloads": 6},
}
CANDIDATE_MIGRATIONS = {"asm2arm", "c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized", "avo"}


def _norm_pkg_dir(pkg):
    return str(pkg or "").strip().lstrip("./").rstrip("/") or "."


def _match_status_section(results, state_doc):
    """算子库匹配情况 + 待验证汇总 + 资产沉淀缺口四分桶提示。"""
    buckets = {
        "三库算子 / c2plan9.py 生成": [],
        "avo 生成器产物": [],
        "手写 Plan 9": [],
        "豁免（hw-probe / na）": [],
    }
    targets = []
    if isinstance(state_doc, dict):
        targets = [t for t in (state_doc.get("required_targets") or []) if isinstance(t, dict)]

    gaps = []
    for t in targets:
        tid = str(t.get("id") or "")
        blob = f"{t.get('route', '')} {t.get('generated_by', '')}".lower()
        if t.get("status") == "na" or t.get("kernel_kind") == "hw-probe":
            buckets["豁免（hw-probe / na）"].append(tid)
        elif (
            t.get("c2plan9_generated")
            or t.get("operator_id")
            or t.get("asm2arm_generated")
            or any(k in blob for k in ("c2plan9", "standard-kernel", "skeleton", "sonic", "asm2arm"))
        ):
            buckets["三库算子 / c2plan9.py 生成"].append(tid)
            if t.get("status") == "migrated" and not t.get("operator_id"):
                gaps.append(f"`[missing-operator / missing-optimization]` `{tid}`: 未关联算子 ID，可后续补充 `operators/<id>.json` 与优化实现")
        elif "avo" in blob:
            buckets["avo 生成器产物"].append(tid)
        else:
            buckets["手写 Plan 9"].append(tid)
            if t.get("status") == "migrated" and not t.get("operator_id"):
                gaps.append(f"`[missing-operator / missing-optimization]` `{tid}`: 可抽象并沉淀为三库算子与优化实现")

    pending = []
    for entry in results.get("entries") or []:
        name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
        base_id = entry.get("baseline")
        selected = entry.get("selected")
        if selected and base_id and selected == base_id:
            gaps.append(f"`[misrouted]` `{name}`: 候选性能未胜出基线，建议复查算子 `match_rules` 或 tier 选择")
        for ident, row in (entry.get("variants") or {}).items():
            row = row or {}
            if str(row.get("functional", "")) == "failed":
                continue
            if str(row.get("performance", "")) == "待验证":
                pending.append(f"{name} / {ident}")

    lines = ["## 算子库匹配情况", ""]
    if targets:
        lines += ["| 档位 | 数量 | 目标 |", "| --- | ---: | --- |"]
        for label, ids in buckets.items():
            lines.append(f"| {label} | {len(ids)} | {', '.join(f'`{i}`' for i in ids[:8]) or '-'} |")
    else:
        lines.append("未提供 `migration_state.json`，无法按目标归类；请通过 `state_manager.py render` 生成。")
    lines += ["", "## 待验证汇总", ""]
    if pending:
        lines += [f"- {p}" for p in sorted(set(pending))]
    else:
        lines.append("- 无待验证条目")
    lines += ["", "## 资产沉淀缺口（四分桶提示）", ""]
    if gaps:
        lines += [f"- {g}" for g in gaps]
    else:
        lines.append("- 无明显缺口")
    return lines


def operator_report(results, evidence, state_doc=None):
    migrated_pkgs = set()
    migrated_isas_by_pkg = {}
    if isinstance(state_doc, dict):
        for t in state_doc.get("required_targets", []) or []:
            if isinstance(t, dict) and t.get("status") == "migrated":
                pnorm = _norm_pkg_dir(t.get("package"))
                migrated_pkgs.add(pnorm)
                isa = str(t.get("selected_isa") or "").strip().lower()
                if isa:
                    migrated_isas_by_pkg.setdefault(pnorm, set()).add(isa)
    applied, samples = [], []
    effects = {"faster": "显著加快", "slower": "显著变慢", "unclear": "差异不明确"}
    for entry in results["entries"]:
        name = entry["package_dir"] + "/" + entry["entry"]
        pkg_norm = _norm_pkg_dir(entry.get("package_dir"))
        non_base_ids = [k for k in entry["variants"] if k != entry.get("baseline")]
        entry_has_accepted = bool(
            entry.get("selected") and entry.get("selected") != entry.get("baseline")
        ) or any(
            (entry["variants"][k] or {}).get("performance") == "已采用"
            for k in non_base_ids
        )
        for ident, row in entry["variants"].items():
            if ident == entry.get("baseline"):
                continue
            is_cand = row.get("migration") in CANDIDATE_MIGRATIONS or bool(row.get("measurements"))
            if not is_cand:
                continue
            feats = ",".join(row.get("features") or [])
            rule_desc = " / ".join(filter(None, (row.get("migration"), ident, feats)))
            meas = row.get("measurements") or {}
            gm = row.get("geomean_ratio")
            sel_reason = row.get("selection_reason")
            if meas:
                if gm is None:
                    gm = _geomean([float(d["paired_median_ratio"]) for d in meas.values()])
                if not sel_reason:
                    _, sel_reason, _, _ = evaluate_candidate(meas)
                geomean_str = f"{float(gm):.3f} ({(1.0 - float(gm)) * 100:+.1f}%)"
            else:
                geomean_str = "—"
            perf_label = row.get("performance")
            if not entry_has_accepted and perf_label == "已测未采用" and pkg_norm in migrated_pkgs:
                pkg_isas = migrated_isas_by_pkg.get(pkg_norm, set())
                ident_l = str(ident or "").lower()
                feats_l = {str(f).lower() for f in (row.get("features") or [])}
                if len(non_base_ids) == 1 or any(isa in ident_l or isa in feats_l for isa in pkg_isas):
                    perf_label = "已接入（强制汇编约束）"
            status = " · ".join(
                filter(None, (perf_label, sel_reason, row.get("reason") or entry.get("reason")))
            )
            encoding = row.get("migration")
            applied.append(
                line((name, ident, rule_desc, encoding, row.get("functional"), geomean_str, status,
                      entry.get("logs")))
            )
            for workload, data in meas.items():
                base, candidate = data["median_baseline_ns"], data["median_candidate_ns"]
                improvement = ((base - candidate) / base * 100) if base > 0 else 0.0
                speedup = f"{base / candidate:.3g}×" if candidate > 0 else "—"
                samples.append(
                    line((
                        name,
                        ident,
                        workload,
                        entry.get("baseline"),
                        f"{base:g} → {candidate:g}",
                        f"{improvement:+.2f}%",
                        speedup,
                        effects.get(data["effect"], data["effect"]),
                    ))
                )

    lines = [
        "# Plan 9 算子优化报告",
        "",
        f"阶段 4 验证记录 `{evidence}`",
        "",
        "## 已接入的算子候选",
        "",
    ]
    if applied:
        lines += [
            line(("真实入口", "候选", "规则 / ISA / 范围", "发码 / 路线", "功能", "几何均值", "阶段 4 选型 / 依据", "候选清单 / 日志")),
            "|" + "---|" * 8,
            *applied,
        ]
    else:
        lines.append("验证记录中未发现已接入的算子候选。")
    lines += ["", "## 同入口实测", ""]
    if samples:
        lines += [
            "耗时改善率为（基线中位数 − 候选中位数）÷ 基线中位数。负值表示耗时增加。",
            "每行对应一个入口、候选和负载。多个算子共用该候选的入口性能结果。",
            "",
            line(("真实入口", "候选", "负载", "基线", "中位耗时 ns/op", "耗时改善率", "加速比", "实测结论")),
            "|" + "---|" * 8,
            *samples,
        ]
    else:
        lines.append("验证记录中暂无同入口性能实测。")
    lines += ["", *_match_status_section(results, state_doc)]
    return "\n".join(lines) + "\n"


def _score_discovered_entry(entry, spec_path):
    base_id = entry.get("baseline")
    variants = entry.get("variants") or {}
    cands = [v for k, v in variants.items() if k != base_id]
    has_passed_meas = int(
        any(v.get("functional") == "passed" and bool(v.get("measurements")) for v in cands)
    )
    dir_l = spec_path.parent.name.lower()
    is_final = int("final" in dir_l and "screen" not in dir_l)
    is_cand_selected = int(bool(entry.get("selected") and entry.get("selected") != base_id))
    max_meas = max((len(v.get("measurements") or {}) for v in cands), default=0)
    try:
        mtime = spec_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (has_passed_meas, is_final, is_cand_selected, max_meas, mtime)


def discover_result_entries(scan_dir):
    """Discover `results.json` under scan_dir and keep the highest-quality record per (pkg, entry)."""
    root = Path(scan_dir)
    if not root.is_dir():
        return [], []
    best = {}
    for sp in sorted(root.rglob("results.json")):
        try:
            doc = read(sp)
        except (OSError, ValueError):
            continue
        if doc.get("schema_version") != 1 or not isinstance(doc.get("entries"), list):
            continue
        for entry in doc["entries"]:
            if not isinstance(entry, dict) or not entry.get("entry"):
                continue
            key = (str(entry.get("package_dir") or ""), str(entry.get("entry") or ""))
            score = _score_discovered_entry(entry, sp)
            prev = best.get(key)
            if prev is None or score > prev[0]:
                best[key] = (score, entry, sp)
    ordered = sorted(best.values(), key=lambda x: (str(x[1].get("package_dir") or ""), str(x[1].get("entry") or "")))
    entries = [item[1] for item in ordered]
    spec_paths = list(dict.fromkeys(item[2] for item in ordered))
    return entries, spec_paths


def render_operator_report_from_dir(scan_dir, out_path, state_doc=None):
    entries, spec_paths = discover_result_entries(scan_dir)
    if not entries:
        return None
    merged = {"schema_version": 1, "entries": entries}
    evidence = f"{Path(scan_dir).resolve()} ({len(spec_paths)} specs)"
    document = operator_report(merged, evidence, state_doc=state_doc)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8")
    return out


def _slug(text):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_") or "x"


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _copy_tree(src, dst):
    """Hardlink copy of a worker tree; falls back to a full copy when linking fails."""
    ignore = shutil.ignore_patterns(*sorted(EXCLUDED_DIRS))
    try:
        shutil.copytree(src, dst, symlinks=True, copy_function=_link_or_copy, ignore=ignore)
    except OSError:
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst, symlinks=True, ignore=ignore)


def _install_file(src, dst):
    """Install a candidate file without touching any hardlinked source inode."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    shutil.copy2(src, dst)


def _parse_candidate(raw):
    parts = str(raw).split(":")
    check(
        len(parts) == 5,
        f"--candidate expects <pkg>:<symbol>:<id>:<tier>:<file>[,<file>...], got {raw!r}",
    )
    pkg, symbol, ident, tier, files = parts
    check(NAME.fullmatch(ident), f"Invalid candidate ID: {ident!r}")
    check(tier in TIERS, f"Invalid tier {tier!r} for candidate {ident}; use {'|'.join(TIERS)}")
    names = [f.strip() for f in files.split(",") if f.strip()]
    check(names, f"Candidate {ident} lists no files")
    for name in names:
        check(name.endswith(CANDIDATE_SUFFIXES), f"Candidate file must end with {'/'.join(CANDIDATE_SUFFIXES)}: {name}")
    return {"package_dir": _norm_pkg_dir(pkg), "entry": symbol.strip(), "id": ident, "tier": tier, "files": names}


def _list_names(go, package_dir):
    proc = subprocess.run(
        [go, "test", "-list", ".*", "."],
        cwd=package_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stdout + proc.stderr)[-1200:]
        raise ValueError("go test -list failed in the candidate tree; fix the compile error first:\n" + tail)
    tests, benches = [], []
    for line in (proc.stdout or "").splitlines():
        name = line.strip()
        if TEST.fullmatch(name):
            tests.append(name)
        elif BENCH.fullmatch(name):
            benches.append(name)
    return sorted(dict.fromkeys(tests)), sorted(dict.fromkeys(benches))


def _select_benchmarks(found, first_file, symbol):
    if len(found) <= 4:
        return list(found)
    try:
        from go_verify_gate import select_covering_benchmarks
    except ImportError:
        return found[:2]
    selected, per_target = select_covering_benchmarks([{"path": first_file, "text_symbols": [symbol]}], found)
    return list(per_target.get(first_file) or selected[:2] or found[:2])


def _parse_entry_override(raw, kind):
    """Parse `PKG:SYMBOL=NAME[,NAME...]` for --entry-tests / --entry-benchmarks."""
    check("=" in raw and ":" in raw.split("=", 1)[0], f"--entry-{kind} expects PKG:SYMBOL=NAME[,NAME...], got {raw!r}")
    key, _, names = raw.partition("=")
    pkg, symbol = key.split(":", 1)
    items = [n.strip() for n in names.split(",") if n.strip()]
    check(items, f"--entry-{kind} {raw!r} lists no names")
    pattern = TEST if kind == "tests" else BENCH
    for name in items:
        check(pattern.fullmatch(name), f"--entry-{kind} {raw!r}: invalid name {name!r}")
    return (_norm_pkg_dir(pkg), symbol.strip()), items


def _parse_tag_list(raw):
    tags = [t.strip() for t in re.split(r"[,\s]+", str(raw or "")) if t.strip()]
    for tag in tags:
        check(re.fullmatch(r"[A-Za-z0-9_.]+", tag), f"Invalid Go build tag: {tag!r}")
    return tags


def scaffold(
    tree,
    out,
    candidates,
    baseline_id=BASELINE_ID,
    go="go",
    tests=None,
    benchmarks=None,
    perf=True,
    entry_tests=None,
    entry_benchmarks=None,
    baseline_tags=None,
):
    """Build candidate trees and an entries.json verification spec from a worker tree."""
    tree = Path(tree).resolve(strict=True)
    out = Path(out).resolve()
    check(not out.exists() or not any(out.iterdir()), f"Output directory already exists and is not empty: {out}")
    check(
        not out.is_relative_to(tree),
        f"Output directory must live outside the worker tree (copying {tree} into {out} would recurse)",
    )
    parsed = [_parse_candidate(raw) for raw in candidates]
    check(parsed, "scaffold needs at least one --candidate")
    groups = defaultdict(list)
    for cand in parsed:
        groups[(cand["package_dir"], cand["entry"])].append(cand)
    for key, group in groups.items():
        check(len({c["id"] for c in group}) == len(group), f"Repeated candidate id for {key[0]}/{key[1]}")
        check(inside(tree, key[0]).is_dir(), f"Package directory not found in the worker tree: {key[0]}")
    for cand in parsed:
        for name in cand["files"]:
            check(inside(tree, name).is_file(), f"Candidate file not found in the worker tree: {name}")
    tests_map = dict(_parse_entry_override(raw, "tests") for raw in (entry_tests or []))
    benches_map = dict(_parse_entry_override(raw, "benchmarks") for raw in (entry_benchmarks or []))
    known = ", ".join(f"{p}/{s}" for p, s in sorted(groups))
    for label, mapping in (("--entry-tests", tests_map), ("--entry-benchmarks", benches_map)):
        for key in mapping:
            check(key in groups, f"{label} names unknown entry {key[0]}/{key[1]} (known: {known})")
    baseline_tag_list = _parse_tag_list(baseline_tags) if baseline_tags else []

    out.mkdir(parents=True, exist_ok=True)
    trees_root = out / "trees"
    trees_root.mkdir()
    base_name = _slug(baseline_id)
    base_tree = trees_root / base_name
    _copy_tree(tree, base_tree)
    if not baseline_tag_list:
        # Default baseline strips the candidate files so the pure-Go fallback compiles.
        # With --baseline-tags the files stay and the tags select the fallback, which is
        # required when stripping them would break the dual-arch build-tag mutex.
        for cand in parsed:
            for name in cand["files"]:
                target = inside(base_tree, name)
                if target.is_symlink() or target.exists():
                    target.unlink()

    entries = []
    for (package_dir, entry), group in sorted(groups.items()):
        rows = []
        first_tree = None
        for cand in group:
            tree_name = f"{_slug(package_dir)}___{_slug(entry)}__{cand['id']}"
            cand_tree = trees_root / tree_name
            _copy_tree(base_tree, cand_tree)
            for name in cand["files"]:
                _install_file(tree / name, cand_tree / name)
            first_tree = first_tree or cand_tree
            rows.append({"id": cand["id"], "tree": f"trees/{tree_name}", "migration": "c2plan9", "tier": cand["tier"]})
        override_tests = tests_map.get((package_dir, entry))
        override_benches = benches_map.get((package_dir, entry))
        discovered = None
        if override_tests is None and tests is None or override_benches is None and benchmarks is None:
            found_tests, found_benches = _list_names(go, inside(first_tree, package_dir))
            discovered = (found_tests, _select_benchmarks(found_benches, group[0]["files"][0], entry))
        if override_tests is not None:
            entry_tests = list(override_tests)
        elif tests is not None:
            entry_tests = list(tests)
        else:
            entry_tests = list(discovered[0])
        if override_benches is not None:
            entry_benches = list(override_benches)
        elif benchmarks is not None:
            entry_benches = list(benchmarks)
        else:
            entry_benches = list(discovered[1])
        check(entry_tests, f"No Go tests found for {package_dir}/{entry}; pass --tests with the real test names")
        if len(entry_tests) > 20:
            sys.stderr.write(
                f"plan9_verify_entries: WARNING: {len(entry_tests)} tests selected for {package_dir}/{entry}; "
                "pass --tests to narrow the functional surface\n"
            )
        compare_perf = bool(perf and entry_benches)
        check(
            perf is False or entry_benches,
            f"No Go benchmarks found for {package_dir}/{entry}; run go_verify_gate.py render-bench first, "
            "or pass --benchmarks, or pass --no-perf for functional-only verification",
        )
        for row in rows:
            row["perf"] = compare_perf
        baseline_row = {"id": baseline_id, "tree": f"trees/{base_name}"}
        if baseline_tag_list:
            baseline_row["tags"] = baseline_tag_list
        entries.append(
            {
                "package_dir": package_dir,
                "entry": entry,
                "tests": entry_tests,
                "benchmarks": entry_benches if compare_perf else [],
                "baseline": baseline_row,
                "candidates": rows,
            }
        )

    doc = {"schema_version": 1, "entries": entries}
    spec = out / SPEC_NAME
    spec.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    prepare(out, doc)  # fail here rather than at run time when the spec is unusable
    return {
        "spec": str(spec),
        "baseline_tree": str(base_tree),
        "perf": bool(perf),
        "entries": [
            {
                "package_dir": e["package_dir"],
                "entry": e["entry"],
                "tests": e["tests"],
                "benchmarks": e["benchmarks"],
                "candidates": [{"id": r["id"], "tier": r["tier"], "tree": str(out / r["tree"])} for r in e["candidates"]],
            }
            for e in entries
        ],
    }


def merge_results(inputs, output):
    """Merge per-worker results.json files into the single file the evaluator reads."""
    docs = []
    for raw in inputs:
        path = Path(raw)
        doc = read(path)
        check(
            doc.get("schema_version") == 1 and isinstance(doc.get("entries"), list),
            f"Not a results.json document: {path}",
        )
        docs.append((path, doc))
    check(docs, "merge needs at least one --input")
    modes = {str(doc.get("mode") or "") for _, doc in docs}
    check(len(modes) == 1, f"Cannot merge results from different modes: {sorted(modes)}")
    rounds_set = {doc.get("rounds") for _, doc in docs}
    benchtime_set = {doc.get("benchtime") for _, doc in docs}
    check(len(rounds_set) == 1, f"Cannot merge results measured with different rounds: {sorted(map(str, rounds_set))}")
    check(len(benchtime_set) == 1, f"Cannot merge results measured with different benchtime: {sorted(map(str, benchtime_set))}")
    spec_shas = sorted({str(doc.get("spec_sha256") or "") for _, doc in docs if doc.get("spec_sha256")})
    best = {}
    for path, doc in docs:
        mtime = path.stat().st_mtime
        for entry in doc.get("entries") or []:
            if not isinstance(entry, dict) or not entry.get("entry"):
                continue
            key = (str(entry.get("package_dir") or ""), str(entry["entry"]))
            if key not in best or mtime >= best[key][0]:
                best[key] = (mtime, entry)
    first = docs[0][1]
    merged = {
        "schema_version": 1,
        "mode": first.get("mode"),
        "rounds": first.get("rounds"),
        "benchtime": first.get("benchtime"),
        "merged": True,
        "merged_from": [str(path) for path, _ in docs],
        "entries": [best[key][1] for key in sorted(best)],
    }
    if len(spec_shas) == 1:
        merged["spec_sha256"] = spec_shas[0]
    elif spec_shas:
        merged["spec_sha256_list"] = spec_shas
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged


TUNING_HINTS = (
    "热字段进局部标量",
    "64-bit tail64 续装",
    "ctz 移出循环",
    "核对 SVE VLA 尾循环与热循环内联/栈帧",
    "单流 4/8B 打包写回",
)


def feedback_text(doc, entry_filter=None):
    """Render a right-but-slow paragraph per rejected candidate from a results.json."""
    lines = []
    for entry in doc.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
        if entry_filter and entry_filter not in (name, entry.get("entry")):
            continue
        base, selected = entry.get("baseline"), entry.get("selected")
        losers = []
        for ident, row in (entry.get("variants") or {}).items():
            if ident == base or ident == selected or not isinstance(row, dict):
                continue
            if not row.get("measurements"):
                continue
            losers.append((ident, row))
        if not losers:
            continue
        lines.append(f"## {name}")
        if selected == base:
            lines.append("全部候选落选，纯 Go 基线被保留。强制 ARM64 汇编改造下必须继续调优，不得回退纯 Go。")
        for ident, row in losers:
            measurements = row["measurements"]
            faster = sum(1 for m in measurements.values() if m.get("effect") == "faster")
            slower = sum(1 for m in measurements.values() if _is_material_regression(m))
            lines.append(f"### 候选 {ident}（{row.get('selection_reason') or 'rejected'}，geomean {row.get('geomean_ratio')}）")
            lines.append(f"- 负载 {len(measurements)} 个：更快 {faster}，更慢 {slower}，未决 {len(measurements) - faster - slower}")
            worst = sorted(
                measurements.items(),
                key=lambda kv: float(kv[1].get("paired_median_ratio") or 0),
                reverse=True,
            )[:3]
            for workload, m in worst:
                lines.append(
                    f"- 最慢 {workload}: 比值 {m.get('paired_median_ratio')}"
                    f"（候选 {m.get('median_candidate_ns')} ns 对基线 {m.get('median_baseline_ns')} ns，p={m.get('p')}）"
                )
            if row.get("micro_regressions"):
                lines.append("- 微输入退化: " + ", ".join(str(x) for x in row["micro_regressions"]))
            counters = (entry.get("perf_stat") or {}).get(ident) or {}
            shown = [f"{k}={counters[k]}" for k in ("ipc", "branch-misses", "L1-icache-load-misses") if k in counters]
            if shown:
                lines.append("- perf stat: " + ", ".join(shown))
        lines.append("- 可尝试: " + "；".join(TUNING_HINTS))
        lines.append("")
    if not lines:
        return "No rejected candidates in the given results.\n"
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "scaffold", "merge", "feedback", "quick-verify"])
    p.add_argument("--spec", type=Path, help="Verification spec/results JSON (run/feedback)")
    p.add_argument("--output", type=Path, help="run/quick-verify: new result directory; scaffold: scaffold directory; merge: merged results.json")
    p.add_argument("--go", default="go")
    p.add_argument("--mode", choices=["screen", "final"], default="final",
                   help="screen: 3 rounds/50ms/30s filter; final: 3 rounds/50ms/45s lightweight verification (default)")
    p.add_argument("--from-screen", type=Path, default=None,
                   help="run --mode final: read screen results.json and promote only winning candidate(s) vs baseline")
    p.add_argument("--gocache", type=Path, default=None,
                   help="Shared GOCACHE directory reused across all candidate trees")
    p.add_argument("--rounds", type=int, default=None)
    p.add_argument("--benchtime", default=None, help="Override go test -benchtime (e.g. 150ms, 300ms)")
    p.add_argument("--rounds-adaptive", action="store_true",
                   help="Stop benchmarks early on decisive geomean win or decisive regression after probe rounds")
    p.add_argument("--budget", type=float, default=None, metavar="SECONDS",
                   help="Wall-clock budget for benchmark sampling (pass 0 to disable)")
    p.add_argument("--gomaxprocs", type=int, default=None, help="Pin GOMAXPROCS during benchmark measurement (e.g. 1)")
    p.add_argument("--max-workloads", type=int, default=None,
                   help="Cap expanded benchmark count via stratified sampling (default: 6; 0 disables)")
    p.add_argument("--perf-stat", action="store_true",
                   help="Collect optional single-pass perf stat PMU counters on baseline vs winner")
    p.add_argument("--test-cache", type=Path, default=None,
                   help="Read/write functional test conclusions per entry; passed tests are recorded for reuse")
    p.add_argument("--tree", type=Path, help="Worker tree to copy candidate trees from (scaffold)")
    p.add_argument(
        "--candidate",
        action="append",
        default=[],
        metavar="PKG:SYMBOL:ID:TIER:FILES",
        help="scaffold: <pkg>:<symbol>:<id>:<tier>:<file>[,<file>...], tier is scalar|neon|sve (repeatable)",
    )
    p.add_argument("--baseline-id", default=BASELINE_ID, help="scaffold: baseline row id (default go-base)")
    p.add_argument("--tests", nargs="*", default=None, help="scaffold: named Go tests to use instead of discovery")
    p.add_argument("--benchmarks", nargs="*", default=None, help="scaffold: named Go benchmarks to use instead of discovery")
    p.add_argument("--entry-tests", action="append", default=[], metavar="PKG:SYMBOL=NAMES",
                   help="scaffold/quick-verify: per-entry Go tests (comma separated), overrides --tests for that entry (repeatable)")
    p.add_argument("--entry-benchmarks", action="append", default=[], metavar="PKG:SYMBOL=NAMES",
                   help="scaffold/quick-verify: per-entry Go benchmarks (comma separated), overrides --benchmarks for that entry (repeatable)")
    p.add_argument("--baseline-tags", default="",
                   help="scaffold/quick-verify: build tags for the baseline row (e.g. noasmtest); keeps the candidate files in the baseline tree instead of stripping them")
    p.add_argument("--no-perf", action="store_true", help="scaffold: functional-only verification (candidates get perf=false)")
    p.add_argument("--input", action="append", default=[], type=Path, help="merge: results.json to merge (repeatable)")
    p.add_argument("--entry", help="feedback: only this entry (package_dir/entry or entry name)")
    a = p.parse_args()
    try:
        if a.action == "quick-verify":
            check(a.tree and a.candidate and a.output, "quick-verify requires --tree, --output and at least one --candidate")
            check(not a.spec, "quick-verify does not take --spec")
            out_dir = a.output.resolve()
            check(not out_dir.exists() or not any(out_dir.iterdir()), f"Output directory already exists and is not empty: {out_dir}")
            sc_dir = out_dir / "_scaffold"
            scaffold(
                a.tree,
                sc_dir,
                a.candidate,
                baseline_id=a.baseline_id,
                go=a.go,
                tests=a.tests,
                benchmarks=a.benchmarks,
                perf=not a.no_perf,
                entry_tests=a.entry_tests,
                entry_benchmarks=a.entry_benchmarks,
                baseline_tags=a.baseline_tags,
            )
            spec_path = sc_dir / SPEC_NAME
            entries = prepare(sc_dir, read(spec_path))
            cfg = MODE_DEFAULTS["final"]
            rounds = cfg["rounds"] if a.rounds is None else a.rounds
            benchtime = cfg["benchtime"] if a.benchtime is None else a.benchtime
            budget_s = cfg["budget"] if a.budget is None else (None if a.budget <= 0 else a.budget)
            max_workloads = cfg["max_workloads"] if a.max_workloads is None else a.max_workloads
            check(
                cfg["min_rounds"] <= rounds <= cfg["max_rounds"],
                f"quick-verify needs {cfg['min_rounds']}–{cfg['max_rounds']} paired samples",
            )
            gocache_dir = a.gocache or _infer_gocache(out_dir)
            cache_doc = read(a.test_cache) if (a.test_cache and a.test_cache.exists()) else {}
            results = []
            output = out_dir / "results.json"
            compiled_cache = {}
            with tempfile.TemporaryDirectory(prefix="abba-bins-", dir=out_dir) as bin_tmp:
                for i, e in enumerate(entries):
                    results.append(
                        verify(
                            a.go, e, out_dir / f"entry-{i}", rounds,
                            adaptive=True,
                            budget_s=budget_s,
                            test_cache=cache_doc,
                            benchtime=benchtime,
                            gomaxprocs=a.gomaxprocs,
                            screen_mode=False,
                            max_workloads=max_workloads,
                            perf_stat=a.perf_stat,
                            compiled_cache=compiled_cache,
                            bin_dir=bin_tmp,
                            gocache=gocache_dir,
                        )
                    )
                    with tempfile.NamedTemporaryFile(mode="w", dir=out_dir, encoding="utf-8", delete=False) as f:
                        json.dump(
                            {
                                "schema_version": 1,
                                "spec_sha256": sha(spec_path),
                                "mode": "final",
                                "rounds": rounds,
                                "benchtime": benchtime,
                                "entries": results,
                            },
                            f,
                            ensure_ascii=False,
                            indent=2,
                        )
                    Path(f.name).replace(output)
            if a.test_cache and cache_doc is not None:
                a.test_cache.parent.mkdir(parents=True, exist_ok=True)
                a.test_cache.write_text(json.dumps(cache_doc, ensure_ascii=False, indent=1), encoding="utf-8")
            failed = any(
                v["functional"] == "failed" or v["performance"] == "待验证"
                for entry in results
                for v in entry["variants"].values()
            )
            if failed:
                p.exit(1, f"See functional or performance gaps in {output}\n")
            print(str(output))
            return 0
        if a.action == "scaffold":
            check(a.tree and a.candidate and a.output, "scaffold requires --tree, --output and at least one --candidate")
            check(not a.spec, "scaffold does not take --spec")
            summary = scaffold(
                a.tree,
                a.output,
                a.candidate,
                baseline_id=a.baseline_id,
                go=a.go,
                tests=a.tests,
                benchmarks=a.benchmarks,
                perf=not a.no_perf,
                entry_tests=a.entry_tests,
                entry_benchmarks=a.entry_benchmarks,
                baseline_tags=a.baseline_tags,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return 0
        if a.action == "merge":
            check(a.input and a.output, "merge requires --input (repeatable) and --output <results.json>")
            merge_results(a.input, a.output)
            print(str(a.output))
            return 0
        if a.action == "feedback":
            check(a.spec is not None, "feedback requires --spec <results.json>")
            sys.stdout.write(feedback_text(read(a.spec), a.entry))
            return 0
        check(a.spec is not None, "--spec is required for run")
        spec_path = a.spec
        entries = prepare(spec_path.resolve().parent, read(spec_path))
        cfg = MODE_DEFAULTS[a.mode]
        rounds = cfg["rounds"] if a.rounds is None else a.rounds
        benchtime = cfg["benchtime"] if a.benchtime is None else a.benchtime
        budget_s = cfg["budget"] if a.budget is None else (None if a.budget <= 0 else a.budget)
        default_cap = cfg["max_workloads"]
        max_workloads = default_cap if a.max_workloads is None else a.max_workloads
        check(
            a.output and cfg["min_rounds"] <= rounds <= cfg["max_rounds"],
            f"run ({a.mode}) needs --output and {cfg['min_rounds']}–{cfg['max_rounds']} paired samples",
        )
        if a.from_screen:
            screen_doc = read(a.from_screen)
            screen_by_key = {
                (_norm_pkg_dir(se.get("package_dir")), str(se.get("entry") or "")): se
                for se in (screen_doc.get("entries") or [])
                if isinstance(se, dict)
            }
            for e in entries:
                se = screen_by_key.get((_norm_pkg_dir(e.get("package_dir")), str(e.get("entry") or "")))
                if not se:
                    continue
                winner_id = se.get("selected")
                base_id = se.get("baseline") or e["baseline"]["id"]
                if not winner_id or winner_id == base_id:
                    continue
                cand_map = {c["id"]: c for c in e["candidates"]}
                if winner_id not in cand_map:
                    continue
                keep_ids = [winner_id]
                win_cand = cand_map[winner_id]
                # Preserve the fastest vector candidate when a scalar candidate won so
                # state_manager's vector_vs_winner gate still receives measured evidence.
                if win_cand.get("tier") == "scalar":
                    vec_rows = []
                    for vid, vrow in (se.get("variants") or {}).items():
                        if vid == winner_id or vid not in cand_map or not isinstance(vrow, dict):
                            continue
                        if vrow.get("tier") in ("neon", "sve") and vrow.get("measurements"):
                            gm_val = vrow.get("geomean_ratio")
                            vec_rows.append((float(gm_val) if gm_val is not None else 999.0, vid))
                    if vec_rows:
                        vec_rows.sort()
                        keep_ids.append(vec_rows[0][1])
                e["candidates"] = [cand_map[cid] for cid in keep_ids]
                e["performance"] = [cid for cid in keep_ids if cid in e["performance"]]
                e["promoted_from_screen"] = keep_ids

        a.output.mkdir(parents=True, exist_ok=False)
        gocache_dir = a.gocache or _infer_gocache(a.output)
        cache_doc = {}
        if a.test_cache and a.test_cache.exists():
            cache_doc = read(a.test_cache)
        results = []
        output = a.output / "results.json"
        compiled_cache = {}
        with tempfile.TemporaryDirectory(prefix="abba-bins-", dir=a.output) as bin_tmp:
            for i, e in enumerate(entries):
                results.append(
                    verify(
                        a.go, e, a.output / f"entry-{i}", rounds,
                        adaptive=a.rounds_adaptive,
                        budget_s=budget_s,
                        test_cache=cache_doc,
                        benchtime=benchtime,
                        gomaxprocs=a.gomaxprocs,
                        screen_mode=(a.mode == "screen"),
                        max_workloads=max_workloads,
                        perf_stat=a.perf_stat,
                        compiled_cache=compiled_cache,
                        bin_dir=bin_tmp,
                        gocache=gocache_dir,
                    )
                )
                with tempfile.NamedTemporaryFile(mode="w", dir=a.output, encoding="utf-8", delete=False) as f:
                    document = {
                        "schema_version": 1,
                        "spec_sha256": sha(spec_path),
                        "mode": a.mode,
                        "rounds": rounds,
                        "benchtime": benchtime,
                        "entries": results,
                    }
                    json.dump(document, f, ensure_ascii=False, indent=2)
                Path(f.name).replace(output)
        if a.test_cache and cache_doc is not None:
            a.test_cache.parent.mkdir(parents=True, exist_ok=True)
            a.test_cache.write_text(json.dumps(cache_doc, ensure_ascii=False, indent=1), encoding="utf-8")
        failed = any(
            v["functional"] == "failed" or v["performance"] == "待验证"
            for entry in results
            for v in entry["variants"].values()
        )
        if failed:
            p.exit(1, f"See functional or performance gaps in {output}\n")
    except (ValueError, OSError, TypeError, KeyError) as exc:
        p.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
