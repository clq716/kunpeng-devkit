#!/usr/bin/env python3
"""Summarize existing representative workload timings for the optimization report."""

import argparse
import json
import math
from statistics import median
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_performance_gate import production_defaults, sealed_policy
from plan9_verify import benchmark_samples, validate_receipt
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref


BASELINES = ("original_arm64", "arm64_scalar")
ROLES = ("representative", "boundary", "diagnostic")


def summarize(workloads, measurements, *, source):
    declared = {}
    for row in workloads:
        name = row.get("id")
        if (not isinstance(name, str) or not name.strip() or name in declared
                or row.get("role") not in ROLES
                or row.get("baseline_kind") not in (*BASELINES, "absolute", None)):
            raise WorkspaceError("Invalid or repeated performance workload: " + repr(name))
        declared[name] = row
    measured = {}
    for row in measurements:
        name = row["id"]
        if name in measured or name not in declared:
            raise WorkspaceError("Invalid or repeated final workload measurement: " + repr(name))
        measured[name] = row

    expected = dict.fromkeys(BASELINES, 0)
    points = {kind: [] for kind in BASELINES}
    excluded = []
    representative_count = 0
    for name, row in declared.items():
        role = row["role"]
        if role != "representative":
            excluded.append({"id": name, "role": role, "reason": "non_representative"})
            continue
        representative_count += 1
        kind = row.get("baseline_kind")
        result = measured.get(name)
        if kind in BASELINES:
            expected[kind] += 1
        if kind not in BASELINES or result is None:
            reason = "no_comparable_baseline" if kind == "absolute" else "missing_comparison"
            excluded.append({"id": name, "role": role, "baseline_kind": kind, "reason": reason})
            continue
        before, after = result["baseline_ns_per_op"], result["candidate_ns_per_op"]
        if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
               for value in (before, after)):
            raise WorkspaceError("Expected positive finite elapsed timings for " + name)
        points[kind].append({**result, "speedup": before / after})

    groups = []
    for kind in BASELINES:
        if not expected[kind]:
            continue
        included = points[kind]
        count = len(included)
        speedup = math.exp(math.fsum(math.log(row["speedup"]) for row in included) / count) if count else None
        groups.append({"baseline_kind": kind, "expected_count": expected[kind], "count": count,
                       "geomean_speedup": speedup, "geomean_time_reduction": 1 - 1 / speedup if count else None,
                       "workloads": included})
    total = sum(len(rows) for rows in points.values())
    status = "unavailable" if total == 0 else "complete" if total == representative_count else "partial"
    return {"schema_version": 1, "source": source, "status": status, "representative_count": representative_count,
            "groups": groups, "excluded": excluded}


def from_verified_delivery(workspace, proposal, verification):
    """Summarize a receipt already checked by the delivery validator."""
    if "performance_policy" not in proposal:
        return summarize([], [], source="verified_default")
    policy = sealed_policy(workspace, proposal["performance_scope"], proposal["performance_policy"])
    if proposal.get("driver_summary_version") != 1:
        # Older receipts may lack the structured proof linking a timing to the final binary.
        return summarize(policy["workloads"], [], source="verified_default")
    defaults = production_defaults(proposal, verification["checks"], policy, {})
    evidence = {check["id"]: check["summary"]["artifact"] for check in verification["checks"]
                if "default_entry" in check.get("summary", {})}
    timings = {row["id"]: row for row in policy["workloads"]}
    measurements = [
        {"id": row["workload"], "entry": row["entry"], "variant": row["variant"],
         "benchmark": timings[row["workload"]].get("default_benchmark", timings[row["workload"]]["benchmark"]),
         "baseline_identity": row["baseline_identity"], "baseline_ns_per_op": row["baseline_ns"],
         "candidate_ns_per_op": row["candidate_ns"], "significant": row["significant"],
         "evidence": evidence[row["check_id"]]}
        for row in defaults if row["baseline_kind"] in BASELINES
    ]
    result = summarize(policy["workloads"], measurements, source="verified_default")
    return {**result, "result_tree": proposal["result_tree"]}


def from_declared_pairs(workspace, spec_path):
    spec = read_json(workspace.path(spec_path))
    if spec.get("schema_version") != 1 or not isinstance(spec.get("workloads"), list):
        raise WorkspaceError("Expected version 1 workload comparisons")
    measurements = []
    seen = set()
    for row in spec["workloads"]:
        comparison = row.get("comparison")
        if comparison is None:
            continue
        name, kind = row["id"], row.get("baseline_kind")
        if kind not in BASELINES:
            raise WorkspaceError("A timing pair needs a comparable baseline: " + str(name))
        if row.get("role") != "representative":
            continue
        benchmark = comparison["benchmark"]
        before, after = (verify_ref(workspace, comparison[key])
                         for key in ("baseline_samples", "candidate_samples"))
        if (before == after or not isinstance(benchmark, str)
                or not benchmark.startswith("Benchmark") or any(char.isspace() for char in benchmark)):
            raise WorkspaceError("Expected separate files for the same benchmark: " + str(name))
        pair = (benchmark, frozenset((before, after)))
        if pair in seen:
            raise WorkspaceError("The same timing pair cannot count as two workloads: " + str(name))
        seen.add(pair)
        old, new = (benchmark_samples(path, benchmark) for path in (before, after))
        measurements.append({"id": name, "benchmark": benchmark, "baseline_ns_per_op": median(old),
                             "candidate_ns_per_op": median(new), "baseline_count": len(old), "candidate_count": len(new),
                             "evidence": {key: comparison[key] for key in ("baseline_samples", "candidate_samples")}})
    return {**summarize(spec["workloads"], measurements, source="declared_pairs"),
            "comparisons": ref(workspace, spec_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--proposal")
    inputs.add_argument("--comparisons")
    parser.add_argument("--verification")
    args = parser.parse_args()
    if bool(args.proposal) != bool(args.verification):
        parser.error("--proposal and --verification are required together")
    try:
        workspace = Workspace(args.work_dir, args.repo)
        if args.comparisons:
            result = from_declared_pairs(workspace, args.comparisons)
        else:
            proposal = read_json(workspace.path(args.proposal))
            receipt = validate_receipt(workspace, args.proposal, args.verification)
            result = from_verified_delivery(workspace, proposal, receipt)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
