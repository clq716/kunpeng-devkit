#!/usr/bin/env python3
"""Run functional checks on migrated entries and compare only installed operator variants."""

import argparse
from collections import defaultdict
import fcntl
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
from plan9_linked import verify_linked

try:
    from migration_workspace import EXCLUDED_DIRS
except ImportError:  # standalone use without the workspace helper on sys.path
    EXCLUDED_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})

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
    check(all(re.fullmatch(r"[A-Za-z0-9_.]+", s) for s in options), "Invalid Go build tag")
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
        components=[],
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
    if not baseline and row.get("manifest"):
        path = (root / row["manifest"]).resolve(strict=True)
        manifest = read(path)
        check(
            manifest["entry"] == entry["entry"]
            and manifest["candidate_id"] == row["id"]
            and manifest["state"] == "generated",
            "Manifest belongs to another entry or candidate",
        )
        installed = inside(tree, row.get("install_dir", entry["package_dir"]))
        for name, digest in manifest["outputs"].items():
            check(
                sha(inside(installed, name)) == digest,
                f"Generated candidate is not installed at {installed / name}",
            )
        variant.update(
            components=manifest["components"],
            encoding=manifest["encoding"]["mode"],
            manifest=str(path),
            manifest_sha256=sha(path),
            reference=manifest["reference"],
            dispatch=manifest["dispatch"],
            baseline_description=manifest.get("baseline"),
            function_id=manifest.get("function_id"),
            cpg_sha256=manifest.get("cpg_sha256"),
            object_sha256=manifest["encoding"].get("object_sha256"),
            features=manifest.get("features", []),
        )
        if any(c["kind"] in ("operator", "fusion") for c in variant["components"]):
            variant["migration"] = "operator"
            check(variant["tests"], "Record an actual-path dispatch test for an installed operator candidate")
        else:
            variant["migration"] = (
                "atom-only" if any(c["kind"] == "atom" for c in variant["components"]) else "compatibility"
            )
    else:
        check(
            baseline
            or row.get("migration")
            in ("compatibility", "atom-only", "unapplied", "c2plan9", "standard-kernel", "playbook", "synthesized", "avo"),
            "Specify an installed manifest or a valid migration route",
        )
    # C1 / v7: recipe-route and c2plan9/standard-kernel/playbook/synthesized/avo candidates
    # opt into same-entry performance comparison cleanly without legacy operator manifests.
    v7_perf_route = row.get("migration") in ("c2plan9", "standard-kernel", "playbook", "synthesized", "avo")
    variant["perf_opt_in"] = (row.get("perf") is True) or (v7_perf_route and row.get("perf") is not False)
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
        perf = [
            v["id"]
            for v in variants
            if any(c["kind"] in ("operator", "fusion") for c in v["components"]) or v.get("perf_opt_in")
        ]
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
            "Performance-compared variants (operator/fusion components or perf opt-in) require named entry benchmarks",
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


def go_test(go, variant, flags, path, extra_env=None):
    argv = [go, "test", *variant["flags"], *flags, "."]
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
    result = subprocess.run(argv, cwd=variant["package"], env=env, capture_output=True, text=True)
    path.write_text(result.stdout + result.stderr, encoding="utf-8")
    check(result.returncode == 0, f"go test failed; see {path}")
    return result.stdout


def functional(go, variant, names, directory, records):
    tasks = [(n, variant["flags"]) for n in dict.fromkeys(names)]
    for n in dict.fromkeys(variant["tests"]):
        task = (n, variant["dispatch_flags"])
        if task not in tasks:
            tasks.append(task)
    for i, (name, flags) in enumerate(tasks):
        pattern = "/".join("^" + re.escape(s) + "$" for s in name.split("/"))
        log = directory / f"{variant['id']}-test-{i}.jsonl"
        item = {
            "test": name,
            "dispatch": name in variant["tests"] and flags == variant["dispatch_flags"],
            "flags": flags,
            "log": str(log),
            "status": "failed",
        }
        records.append(item)
        output = go_test(go, {**variant, "flags": flags}, ["-json", "-count=1", "-run", pattern], log)
        events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        check(
            any(e.get("Test") == name and e["Action"] == "pass" for e in events),
            f"Required test did not run to completion: {name}; see {log}",
        )
        item["status"] = "passed"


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


def measure(go, variant, names, path, logs=None, benchtime=None, extra_env=None):
    values = {}
    groups = list(benchmark_groups(names))
    for index, (pattern, expected) in enumerate(groups):
        log = path if len(groups) == 1 else path.with_name(f"{path.stem}-group-{index}{path.suffix}")
        if logs is not None:
            logs.append(str(log))
        bench_flags = ["-run", "^$", "-bench", pattern, "-count=1"]
        if benchtime:
            bench_flags.extend(["-benchtime", str(benchtime)])
        output = go_test(go, variant, bench_flags, log, extra_env=extra_env)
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


def _resolve_sampled_benchmarks(go, variant, names, max_workloads, extra_env=None):
    if not names or not max_workloads or max_workloads <= 0:
        return list(names), None
    expanded = []
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
    for pattern, _ in benchmark_groups(names):
        res = subprocess.run(
            [go, "test", *variant["flags"], "-run", "^$", "-list", pattern, "."],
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


def _collect_perf_stat(go, variant, names, benchtime, extra_env=None):
    perf_bin = shutil.which("perf")
    if not perf_bin or not names:
        return None
    sample_names = _stratified_sample_list(names, 4)
    pattern = "^(" + "|".join(re.escape(s) for s in sample_names) + ")$"
    bt = str(benchtime or "100ms")
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    cmd = [
        perf_bin, "stat", "-x,", "-e", "cycles,instructions,L1-icache-load-misses,branch-misses",
        go, "test", *variant["flags"], "-run", "^$", "-bench", pattern, "-benchtime", bt, "-count=1", ".",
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


def compare(left, right):
    """Paired two-sided sign test with practical 3% / 2ns noise floor."""
    keys = set(left[0])
    check(all(set(row) == keys for row in left + right), "Benchmark workloads changed during comparison")
    results = {}
    for key in sorted(keys):
        ratios = [r[key] / l[key] for l, r in zip(left, right)]
        wins, losses = sum(x < 1 for x in ratios), sum(x > 1 for x in ratios)
        pairs = wins + losses
        p = min(1.0, 2 * sum(math.comb(pairs, i) for i in range(min(wins, losses) + 1)) / 2**pairs)
        med_base = statistics.median(x[key] for x in left)
        med_cand = statistics.median(x[key] for x in right)
        med_ratio = statistics.median(ratios)
        abs_delta = med_cand - med_base
        within_noise = False
        if p < 0.05:
            if wins > losses:
                effect = "faster"
            elif med_ratio > 1.0 + NOISE_BAND and abs_delta > ABS_NOISE_FLOOR_NS:
                effect = "slower"
            else:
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
        diffs = compare(data[base_id], data[cid])
        ratios = [d["paired_median_ratio"] for d in diffs.values()]
        if not ratios:
            return None
        gm = _geomean(ratios)
        if big_win and gm <= 0.85 and max(ratios) <= 0.95:
            win_cands.append(cid)
        elif gm <= 0.90 and max(ratios) <= 1.03:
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
    lock_file=None,
    screen_mode=False,
    max_workloads=None,
    perf_stat=False,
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
    variants = ([base] if base else []) + candidates
    for v in variants:
        row = {
            k: v[k]
            for k in (
                "components",
                "migration",
                "manifest",
                "encoding",
                "manifest_sha256",
                "dispatch",
                "reference",
                "baseline_description",
                "function_id",
                "cpg_sha256",
                "object_sha256",
                "features",
                "tier",
            )
            if k in v
        }
        tested[v["id"]] = row
        row.update(tests=[], benchmark_logs=[])
        row["performance"] = "待验证" if v is base or v["id"] in entry["performance"] else "无需性能测试"
        try:
            functional(go, v, entry["tests"], directory, row["tests"])
            if v.get("manifest"):
                row["linked_encoding"] = verify_linked(go, v, directory)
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
    selected_benchmarks, sample_meta = _resolve_sampled_benchmarks(
        go, base, entry["benchmarks"], max_workloads, extra_env=extra_env
    )
    if sample_meta is not None:
        outcome["sampled_workloads"] = sample_meta
    lock_fh = None
    try:
        if lock_file is not None:
            lock_path = Path(lock_file)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fh = lock_path.open("a+")
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        i = 0
        while i < rounds:
            order = active[i % len(active) :] + active[: i % len(active)]
            for v in order:
                data[v["id"]].append(
                    measure(
                        go,
                        v,
                        selected_benchmarks,
                        directory / f"{v['id']}-bench-{i}.txt",
                        tested[v["id"]]["benchmark_logs"],
                        benchtime=benchtime,
                        extra_env=extra_env,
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
            differences = compare(data[base["id"]], data[ident])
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
                if dominates(compare(data[winner], data[ident])):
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
                    st = _collect_perf_stat(go, vobj, selected_benchmarks, benchtime, extra_env=extra_env)
                    if st is not None:
                        ps[pv] = st
            if ps:
                outcome["perf_stat"] = ps
        # Persist functional conclusions for test-cache reuse: the same entry
        # probed by a different candidate skips re-running passed tests.
        if test_cache is not None:
            for v in variants:
                if tested[v["id"]].get("functional") == "passed":
                    for item in tested[v["id"]].get("tests", []):
                        test_cache.setdefault(entry["entry"], {})[item.get("test")] = {
                            "variant": v["id"],
                            "status": "passed",
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        }
    except (ValueError, OSError) as exc:
        outcome["reason"] = str(exc)
        for v in active:
            tested[v["id"]]["performance"] = "待验证"
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()
    return outcome


MIGRATIONS = {
    "baseline": "性能基线",
    "operator": "算子已接入",
    "atom-only": "仅原子迁移",
    "compatibility": "仅兼容迁移",
    "unapplied": "仅命中未应用",
}


def omissions(results, path):
    """Join installed match IDs to the same CPG, including fused constituents."""
    doc = read(path)
    check(
        doc.get("schema_version") == 1
        and isinstance(doc.get("matches"), list)
        and isinstance(doc.get("gaps"), list),
        f"Invalid phase 5 match inventory: {path}",
    )
    cpg = doc.get("cpg_sha256")
    check(
        isinstance(cpg, str) and re.fullmatch(r"[a-f0-9]{64}", cpg),
        f"Invalid cpg_sha256 in match inventory: {path}",
    )
    applied = set()
    sve_applied = set()
    sve_footprints = []
    for entry in results["entries"]:
        for row in entry["variants"].values():
            digest = row.get("cpg_sha256")
            if not digest and row.get("manifest") and row.get("manifest_sha256"):
                old = Path(row["manifest"])
                if old.is_file() and sha(old) == row["manifest_sha256"]:
                    digest = read(old).get("cpg_sha256")
            if digest == cpg:
                for component in row.get("components", []):
                    ident = component.get("match_id")
                    if ident:
                        applied.add(ident)
                        if component.get("isa") == "sve":
                            sve_applied.add(ident)
                            sve_footprints.append(set(component.get("instructions", [])))
    members = {}
    families = {m["id"]: m["family"] for m in doc["matches"]}
    for m in doc["matches"]:
        if m["id"] in applied:
            fused = m.get("fusion", {}).get("members", [])
            if fused:
                members[m["id"]] = [families.get(f, f) for f in fused]
                applied.update(fused)
                if m["id"] in sve_applied:
                    sve_applied.update(fused)
    records = []
    for m in doc["matches"]:
        instructions = set(m.get("instructions", []))
        has_sve = any(t.get("isa") == "sve" for t in m.get("templates", []))
        if has_sve:
            if m["id"] in sve_applied or any(instructions and instructions <= part for part in sve_footprints):
                continue
            application = "SVE 待接入" if m["status"] == "matched" else "SVE 待补匹配证据"
        else:
            if m["id"] in applied:
                continue
            application = "已命中未接入" if m["status"] == "matched" else "待补匹配证据"
        records.append(
            {
                "function_id": m["function_id"],
                "region": m.get("blocks", []),
                "match_id": m["id"],
                "operator": m["family"],
                "scope": m["scope"],
                "status": "待验证",
                "application": application,
                "reason": m.get("reason"),
                "requirements": m.get("requirements", []),
                "evidence": m.get("evidence", []),
                "performance": "待验证" if has_sve else "无需性能测试",
            }
        )
    for gap in doc["gaps"]:
        excluded = gap.get("status") in {"not_applicable", "inapplicable", "rejected"}
        records.append(
            {
                "function_id": gap["function_id"],
                "region": [gap["region_id"]] if gap.get("region_id") else [],
                "operator": gap.get("family"),
                "status": "不适用" if excluded else "待验证",
                "application": "未接入",
                "reason": gap["reason"],
                "requirements": gap.get("requirements", []),
                "evidence": gap.get("evidence", []),
                "performance": "无需性能测试" if excluded else "待验证",
            }
        )
    return {
        "source": str(path.resolve()),
        "sha256": sha(path),
        "cpg_sha256": cpg,
        "records": records,
        "fused_operators": members,
    }


def with_matches(results, paths):
    # A later proof inventory for the same graph supersedes its earlier review.
    by_graph = {x["cpg_sha256"]: x for x in results.get("match_inventories", [])}
    for path in paths:
        item = omissions(results, path)
        by_graph[item["cpg_sha256"]] = item
    return {**results, "match_inventories": list(by_graph.values())}


def region_name(part):
    groups = defaultdict(list)
    for ins in part.get("instructions", []):
        location, sep, offset = ins.rpartition("/i")
        groups[location if sep and offset.isdigit() else ins].extend(
            [int(offset)] if sep and offset.isdigit() else []
        )
    regions = []
    for loc, offsets in groups.items():
        intervals = []
        for n in sorted(set(offsets)):
            if intervals and intervals[-1][1] == n - 1:
                intervals[-1][1] = n
            else:
                intervals.append([n, n])
        spans = ",".join(str(a) if a == b else f"{a}–{b}" for a, b in intervals)
        regions.append(loc + ("/i" + spans if spans else ""))
    return ", ".join(regions)


def line(values):
    return (
        "| " + " | ".join(str(v or "—").replace("|", "&#124;").replace("\n", " ") for v in values) + " |"
    )


def fusion_members(results):
    return {
        (item["cpg_sha256"], k): v
        for item in results.get("match_inventories", [])
        for k, v in item.get("fused_operators", {}).items()
    }


def operator_name(part, row, members):
    name = part.get("operator_id") or part.get("rule_id") or part.get("template_id")
    if fused := members.get((row.get("cpg_sha256"), part.get("match_id"))):
        return f"{name} ({' + '.join(fused)})"
    return name


def report(results):
    lines = [
        line(
            (
                "真实入口",
                "候选及应用",
                "源区域",
                "算子 / 范围",
                "ISA / 发码 / 分派",
                "功能",
                "基线及同入口实测",
                "结论",
                "证据及日志",
            )
        ),
        "|" + "---|" * 9,
    ]
    members = fusion_members(results)
    for entry in results["entries"]:
        for ident, row in entry["variants"].items():
            components = row.get("components", [])
            kind = row.get("migration") or (
                "baseline"
                if ident == entry.get("baseline")
                else "operator"
                if any(p.get("kind") in ("operator", "fusion") for p in components)
                else "atom-only"
                if any(p.get("kind") == "atom" for p in components)
                else "compatibility"
            )
            samples = [
                f"{k} {d['median_baseline_ns']:g} → {d['median_candidate_ns']:g} ns/op"
                for k, d in row.get("measurements", {}).items()
            ]
            baseline = entry.get("baseline")
            comparison = " · ".join(v for v in (baseline, row.get("baseline_description"), *samples) if v)
            checks = row.get("tests", [])
            dispatch = [t["test"] for t in checks if t["dispatch"] and t["status"] == "passed"]
            logs = [row.get("manifest"), entry.get("logs")]
            if row.get("linked_encoding"):
                logs.append(row["linked_encoding"]["log"])
            if checks:
                logs.extend(t["log"] for t in checks if t["dispatch"])
            if row.get("benchmark_logs"):
                logs.append(row["benchmark_logs"][0])
            evidence = " · ".join(dict.fromkeys(str(x) for x in logs if x))
            for part in components or [{}]:
                operator = operator_name(part, row, members)
                scope = part.get("coverage", {}).get("kind") or part.get("scope")
                encoding = part.get("encoding")
                if isinstance(encoding, dict):
                    encoding = encoding.get("kind") or encoding.get("mode")
                if not encoding and row.get("encoding"):
                    encoding = ("宿主发码 " if len(components) > 1 else "") + row["encoding"]
                implementation = [part.get("isa", "").upper(), encoding]
                coverage = part.get("coverage", {})
                if coverage.get("kind") == "mixed-encoder-loop":
                    implementation[0] = "SVE 查表/码字准备 + 标量顺序写出"
                    scope = " → ".join(coverage["parts"])
                    resume = coverage.get("consumption", {}).get("resume")
                    if resume:
                        scope += " · " + resume
                    if part.get("width_fallback"):
                        scope += " · 超宽续跑 " + part["width_fallback"]
                elif coverage.get("kind") == "guarded-prefix-window":
                    scope = f"内部首差扫描 · 按 {coverage['consumption']['round_down_to']} 字节源块重放"
                if vector := part.get("source_vector"):
                    scope = " · ".join(filter(None, (scope, "源向量依据 " + vector["reason"])))
                if part.get("kind") in {"operator", "fusion"}:
                    implementation.append("已实测分派 " + ", ".join(dispatch) if dispatch else "分派待验证")
                classification = MIGRATIONS[kind] if kind in MIGRATIONS else kind
                if part.get("kind") == "atom" and kind == "operator":
                    classification = "同入口的原子迁移"
                lines.append(
                    line(
                        (
                            entry["package_dir"] + "/" + entry["entry"],
                            ident + " · " + classification,
                            region_name(part) or row.get("function_id"),
                            " · ".join(filter(None, (operator, scope, part.get("match_id")))),
                            " · ".join(filter(None, implementation)),
                            row["functional"],
                            comparison if row["performance"] != "无需性能测试" else None,
                            " · ".join(
                                filter(None, (row["performance"], row.get("reason") or entry.get("reason")))
                            ),
                            evidence,
                        )
                    )
                )
    for inventory in results.get("match_inventories", []):
        for m in inventory["records"]:
            missing = ", ".join(m.get("requirements", []))
            source = m["function_id"] + (" · " + ", ".join(m["region"]) if m["region"] else "")
            lines.append(
                line(
                    (
                        m["function_id"],
                        m["application"],
                        source,
                        " · ".join(filter(None, (m.get("operator"), m.get("scope"), m.get("match_id")))),
                        None,
                        None,
                        m["performance"],
                        " · ".join(filter(None, (m["status"], m.get("reason"), missing))),
                        " · ".join([inventory["source"], *m.get("evidence", [])[:3]]),
                    )
                )
            )
    return "\n".join(lines)


MODE_DEFAULTS = {
    "screen": {"rounds": 3, "benchtime": "150ms", "budget": 60.0, "min_rounds": 3, "max_rounds": 20},
    "final": {"rounds": 6, "benchtime": "300ms", "budget": 180.0, "min_rounds": 5, "max_rounds": 100},
}
V7_CANDIDATE_MIGRATIONS = {"operator", "c2plan9", "standard-kernel", "playbook", "synthesized"}


def _norm_pkg_dir(pkg: Any) -> str:
    return str(pkg or "").strip().lstrip("./").rstrip("/") or "."


def _match_status_section(results, state_doc):
    """算子库匹配情况 + 待验证汇总（数据来自 state_doc 与验证记录）。"""
    buckets = {
        "标准内核 / c2plan9 转译": [],
        "avo 生成器产物": [],
        "Sonic Native 生成": [],
        "手写 Plan 9": [],
        "豁免（hw-probe / na）": [],
    }
    targets = []
    if isinstance(state_doc, dict):
        targets = [t for t in (state_doc.get("required_targets") or []) if isinstance(t, dict)]

    for t in targets:
        tid = str(t.get("id") or "")
        blob = f"{t.get('route', '')} {t.get('generated_by', '')}".lower()
        if t.get("status") == "na" or t.get("kernel_kind") == "hw-probe":
            buckets["豁免（hw-probe / na）"].append(tid)
        elif t.get("c2plan9_generated"):
            buckets["标准内核 / c2plan9 转译"].append(tid)
        elif "avo" in blob:
            buckets["avo 生成器产物"].append(tid)
        elif "sonic" in blob or "asm2arm" in blob:
            buckets["Sonic Native 生成"].append(tid)
        else:
            buckets["手写 Plan 9"].append(tid)

    pending = []
    for entry in results.get("entries") or []:
        name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
        for ident, row in (entry.get("variants") or {}).items():
            row = row or {}
            if str(row.get("functional", "")) == "failed":
                continue
            if str(row.get("performance", "")) == "待验证":
                pending.append(f"{name} / {ident}")
    for inv in results.get("match_inventories") or []:
        if str(inv.get("status", "")) == "待验证":
            pending.append(f"{inv.get('entry', '')}（匹配清单）")

    lines = ["## 算子库匹配情况", ""]
    if targets:
        lines += ["| 档位 | 数量 | 目标 |", "| --- | ---: | --- |"]
        for label, ids in buckets.items():
            lines.append(f"| {label} | {len(ids)} | {', '.join(f'`{i}`' for i in ids[:8]) or '-'} |")
        lines += [
            "| 返工后通过 | 不适用 | 今天无回炉轮次记录，不做推断 |",
            "| 撤回 | 不适用 | 今天无撤回记录，不做推断 |",
        ]
    else:
        lines.append("未提供 `migration_state.json`，无法按目标归类；请通过 `state_manager.py render` 生成。")
    lines += ["", "## 待验证汇总", ""]
    if pending:
        lines += [f"- {p}" for p in sorted(set(pending))]
    else:
        lines.append("- 无待验证条目")
    return lines


def operator_report(results, evidence, state_doc=None):
    members = fusion_members(results)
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
            parts = [p for p in row.get("components", []) if p.get("kind") in ("operator", "fusion")]
            is_v7_cand = row.get("migration") in V7_CANDIDATE_MIGRATIONS or bool(row.get("measurements"))
            if not parts and not is_v7_cand:
                continue
            rules = []
            for part in parts:
                scope = part.get("coverage", {}).get("kind") or part.get("scope")
                rule = operator_name(part, row, members)
                rules.append(" / ".join(filter(None, (rule, part["isa"].upper(), scope))))
            if not rules:
                feats = ",".join(row.get("features") or [])
                rules.append(" / ".join(filter(None, (row.get("migration"), ident, feats))))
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
            encoding = row.get("encoding") or row.get("migration")
            applied.append(
                line((name, ident, " · ".join(rules), encoding, row.get("functional"), geomean_str, status,
                      row.get("manifest") or entry.get("logs")))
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
        f"阶段 5/6 验证记录 `{evidence}`",
        "",
        "## 已接入的算子候选",
        "",
    ]
    if applied:
        lines += [
            line(("真实入口", "候选", "规则 / ISA / 范围", "发码 / 路线", "功能", "几何均值", "阶段 5/6 选型 / 依据", "候选清单 / 日志")),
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
    merged = {"schema_version": 1, "entries": entries, "match_inventories": []}
    evidence = f"{Path(scan_dir).resolve()} ({len(spec_paths)} specs)"
    document = operator_report(merged, evidence, state_doc=state_doc)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8")
    return out


def _merge_results(spec_paths, matches, scan_dir=None):
    merged = {"schema_version": 1, "entries": [], "match_inventories": []}
    used_specs = []
    if scan_dir is not None:
        scanned_entries, scanned_specs = discover_result_entries(scan_dir)
        merged["entries"].extend(scanned_entries)
        used_specs.extend(scanned_specs)
    seen_keys = {(str(e.get("package_dir") or ""), str(e.get("entry") or "")) for e in merged["entries"]}
    for sp in spec_paths or []:
        doc = read(sp)
        used_specs.append(sp)
        for e in doc.get("entries", []):
            k = (str(e.get("package_dir") or ""), str(e.get("entry") or ""))
            if k in seen_keys:
                merged["entries"] = [x for x in merged["entries"] if (str(x.get("package_dir") or ""), str(x.get("entry") or "")) != k]
            seen_keys.add(k)
            merged["entries"].append(e)
        if doc.get("match_inventories"):
            merged["match_inventories"].extend(doc["match_inventories"])
    return with_matches(merged, matches), used_specs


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


def scaffold(tree, out, candidates, baseline_id=BASELINE_ID, go="go", tests=None, benchmarks=None, perf=True):
    """Build candidate trees and an entries.json verification spec from a worker tree."""
    tree = Path(tree).resolve(strict=True)
    out = Path(out).resolve()
    check(not out.exists() or not any(out.iterdir()), f"Output directory already exists and is not empty: {out}")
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

    out.mkdir(parents=True, exist_ok=True)
    trees_root = out / "trees"
    trees_root.mkdir()
    base_name = _slug(baseline_id)
    base_tree = trees_root / base_name
    _copy_tree(tree, base_tree)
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
        if tests is not None or benchmarks is not None:
            entry_tests = list(tests or [])
            entry_benches = list(benchmarks or [])
        else:
            entry_tests, found_benches = _list_names(go, inside(first_tree, package_dir))
            entry_benches = _select_benchmarks(found_benches, group[0]["files"][0], entry)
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
        entries.append(
            {
                "package_dir": package_dir,
                "entry": entry,
                "tests": entry_tests,
                "benchmarks": entry_benches if compare_perf else [],
                "baseline": {"id": baseline_id, "tree": f"trees/{base_name}"},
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
    best = {}
    for path, doc in docs:
        mtime = path.stat().st_mtime
        for entry in doc.get("entries") or []:
            if not isinstance(entry, dict) or not entry.get("entry"):
                continue
            key = (str(entry.get("package_dir") or ""), str(entry["entry"]))
            if key not in best or mtime >= best[key][0]:
                best[key] = (mtime, entry)
    inventories = {}
    for _, doc in docs:
        for item in doc.get("match_inventories") or []:
            inventories[str(item.get("cpg_sha256") or len(inventories))] = item
    first = docs[0][1]
    merged = {
        "schema_version": 1,
        "mode": first.get("mode"),
        "rounds": first.get("rounds"),
        "benchtime": first.get("benchtime"),
        "merged_from": [str(path) for path, _ in docs],
        "entries": [best[key][1] for key in sorted(best)],
        "match_inventories": list(inventories.values()),
    }
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged


TUNING_HINTS = (
    "热字段进局部标量",
    "64-bit tail64 续装",
    "ctz 移出循环",
    "c2plan9.py --opt-level O2/Os",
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
    p.add_argument("action", choices=["plan", "run", "report", "scaffold", "merge", "feedback"])
    p.add_argument("--spec", action="append", default=[], type=Path, help="Verification spec/results JSON (repeatable for report)")
    p.add_argument("--scan-dir", type=Path, help="Auto-discover and deduplicate results.json under verify dir (for report)")
    p.add_argument("--output", type=Path, help="run: new result directory; scaffold: scaffold directory; merge: merged results.json")
    p.add_argument("--operator-report", type=Path, help="Write a standalone operator report in Markdown")
    p.add_argument("--go", default="go")
    p.add_argument("--mode", choices=["screen", "final"], default="final",
                   help="screen: 3 rounds/150ms/60s fast filter; final: 6 rounds/300ms/180s sign-test confirmation")
    p.add_argument("--rounds", type=int, default=None)
    p.add_argument("--benchtime", default=None, help="Override go test -benchtime (e.g. 150ms, 300ms)")
    p.add_argument("--rounds-adaptive", action="store_true",
                   help="Stop benchmarks early on decisive geomean win or decisive regression after 3 probe rounds")
    p.add_argument("--budget", type=float, default=None, metavar="SECONDS",
                   help="Wall-clock budget for benchmark sampling (pass 0 to disable)")
    p.add_argument("--gomaxprocs", type=int, default=None, help="Pin GOMAXPROCS during benchmark measurement (e.g. 1)")
    p.add_argument("--max-workloads", type=int, default=None,
                   help="Cap expanded benchmark count via stratified sampling (default: 16 screen / 32 final; 0 disables)")
    p.add_argument("--perf-stat", action="store_true",
                   help="Collect optional single-pass perf stat PMU counters on baseline vs winner")
    p.add_argument("--lock-file", type=Path, default=None,
                   help="Exclusive file lock path acquired only during ABBA benchmark sampling across parallel workers")
    p.add_argument("--test-cache", type=Path, default=None,
                   help="Read/write functional test conclusions per entry; passed tests are recorded for reuse")
    p.add_argument(
        "--matches",
        type=Path,
        action="append",
        default=[],
        help="Optional legacy/external match inventory JSON; repeat for additional graphs",
    )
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
    p.add_argument("--no-perf", action="store_true", help="scaffold: functional-only verification (candidates get perf=false)")
    p.add_argument("--input", action="append", default=[], type=Path, help="merge: results.json to merge (repeatable)")
    p.add_argument("--entry", help="feedback: only this entry (package_dir/entry or entry name)")
    a = p.parse_args()
    try:
        if a.action == "scaffold":
            check(a.tree and a.candidate and a.output, "scaffold requires --tree, --output and at least one --candidate")
            check(not a.spec and not a.scan_dir, "scaffold does not take --spec or --scan-dir")
            summary = scaffold(
                a.tree,
                a.output,
                a.candidate,
                baseline_id=a.baseline_id,
                go=a.go,
                tests=a.tests,
                benchmarks=a.benchmarks,
                perf=not a.no_perf,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return 0
        if a.action == "merge":
            check(a.input and a.output, "merge requires --input (repeatable) and --output <results.json>")
            merge_results(a.input, a.output)
            print(str(a.output))
            return 0
        if a.action == "feedback":
            check(len(a.spec) == 1 and not a.scan_dir, "feedback requires exactly one --spec <results.json>")
            sys.stdout.write(feedback_text(read(a.spec[0]), a.entry))
            return 0
        if a.action == "report":
            check(bool(a.spec or a.scan_dir), "report requires --spec and/or --scan-dir")
            results, used_specs = _merge_results(a.spec, a.matches, scan_dir=a.scan_dir)
            summary = report(results)
            if a.operator_report:
                if a.scan_dir and not a.spec:
                    evidence = f"{a.scan_dir.resolve()} ({len(used_specs)} specs)"
                else:
                    evidence = ", ".join(str(sp.resolve()) for sp in used_specs)
                document = operator_report(results, evidence)
                a.operator_report.parent.mkdir(parents=True, exist_ok=True)
                a.operator_report.write_text(document, encoding="utf-8")
            print(summary)
            return
        check(len(a.spec) == 1 and not a.scan_dir, "--spec must be passed exactly once (without --scan-dir) for plan or run")
        spec_path = a.spec[0]
        check(not a.operator_report, "--operator-report is accepted by report")
        entries = prepare(spec_path.resolve().parent, read(spec_path))
        if a.action == "plan":
            check(not a.matches, "--matches is accepted by run and report")
            print(json.dumps(entries, ensure_ascii=False, indent=2, default=str))
            return
        cfg = MODE_DEFAULTS[a.mode]
        rounds = cfg["rounds"] if a.rounds is None else a.rounds
        benchtime = cfg["benchtime"] if a.benchtime is None else a.benchtime
        budget_s = cfg["budget"] if a.budget is None else (None if a.budget <= 0 else a.budget)
        default_cap = 16 if a.mode == "screen" else 32
        max_workloads = default_cap if a.max_workloads is None else a.max_workloads
        check(
            a.output and cfg["min_rounds"] <= rounds <= cfg["max_rounds"],
            f"run ({a.mode}) needs --output and {cfg['min_rounds']}–{cfg['max_rounds']} paired samples",
        )
        a.output.mkdir(parents=True, exist_ok=False)
        cache_doc = {}
        if a.test_cache and a.test_cache.exists():
            cache_doc = read(a.test_cache)
        results = []
        output = a.output / "results.json"
        for i, e in enumerate(entries):
            results.append(
                verify(
                    a.go, e, a.output / f"entry-{i}", rounds,
                    adaptive=a.rounds_adaptive,
                    budget_s=budget_s,
                    test_cache=cache_doc,
                    benchtime=benchtime,
                    gomaxprocs=a.gomaxprocs,
                    lock_file=a.lock_file,
                    screen_mode=(a.mode == "screen"),
                    max_workloads=max_workloads,
                    perf_stat=a.perf_stat,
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
                if i == len(entries) - 1:
                    document = with_matches(document, a.matches)
                json.dump(document, f, ensure_ascii=False, indent=2)
            Path(f.name).replace(output)
        if a.test_cache and cache_doc:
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
