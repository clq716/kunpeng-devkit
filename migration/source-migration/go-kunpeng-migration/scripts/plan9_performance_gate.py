"""Bind Plan 9 selection decisions to frozen workloads and verified samples."""

from pathlib import PurePosixPath
import re

from plan9_performance_policy import evaluate_policy, validate_policy
from plan9_workspace import WorkspaceError, read_json, verify_ref


SCOPED_FIELDS = (
    "id", "entry", "input_sha256", "conditions", "role", "critical", "default_check",
    "default_entry", "baseline_kind", "default_baseline", "max_regression",
    "benchmark", "default_benchmark", "unit", "work_per_op",
)
SCALAR_ROUTES = {"scalar", "go", "pure_go"}


def validate_performance_scope(workspace, reference):
    path = verify_ref(workspace, reference)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the confirmed performance scope outside the project")
    scope = read_json(path)
    if not isinstance(scope.get("workloads"), list) or any(not isinstance(row, dict) for row in scope["workloads"]):
        raise WorkspaceError("Freeze a list of performance workloads before generation")
    if any(set(row) - set(SCOPED_FIELDS) for row in scope["workloads"]):
        raise WorkspaceError("Freeze workload conditions separately from candidate selection")
    for row in scope["workloads"]:
        if (not isinstance(row.get("unit"), str) or not row["unit"].strip()
                or type(row.get("work_per_op")) is not int or row["work_per_op"] <= 0
                or any(not isinstance(row.get(key), str) or not re.fullmatch(r"Benchmark\S+", row[key])
                       for key in ("benchmark", "default_benchmark") if key != "default_benchmark" or key in row)):
            raise WorkspaceError("Freeze the benchmark name, unit and work per operation")
    # Use the same workload validation as selection. Stage 3 does not select a
    # baseline or assign candidate revisions.
    workloads = []
    for row in scope["workloads"]:
        pending = {**row, "best_scalar": "pending", "scalar_variants": ["pending"],
                   "eligible_variants": ["pending"]}
        if "default_check" in row and "baseline_kind" not in row:
            pending["baseline_kind"] = "absolute"
        workloads.append(pending)
    validate_policy({"schema_version": scope.get("schema_version"), "workloads": workloads})
    decisions = scope.get("decisions", [])
    if not isinstance(decisions, list):
        raise WorkspaceError("Expected a list of confirmed scoped performance decisions")
    seen = set()
    workloads = {row["id"] for row in scope["workloads"]}
    for decision in decisions:
        name = decision.get("id")
        if (not isinstance(name, str) or not name.strip() or name in seen or decision.get("workload") not in workloads
                or decision.get("kind") != "mandatory_selection" or decision.get("source") != "user"
                or not isinstance(decision.get("reason"), str) or not decision["reason"].strip()):
            raise WorkspaceError("A performance exception needs a recorded Stage 3 user decision")
        decision_path = verify_ref(workspace, decision["evidence"])
        if decision_path.is_relative_to(workspace.repo) or not decision_path.stat().st_size:
            raise WorkspaceError("Keep actual decision evidence outside the project")
        seen.add(name)
    return scope


def sealed_policy(workspace, scope_ref, policy_ref):
    scope = validate_performance_scope(workspace, scope_ref)
    path = verify_ref(workspace, policy_ref)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the performance policy outside the project")
    policy = validate_policy(read_json(path))
    frozen = {row["id"]: row for row in scope["workloads"]}
    current = {row["id"]: {key: row[key] for key in SCOPED_FIELDS if key in row} for row in policy["workloads"]}
    for name, row in current.items():
        # The project baseline role can be resolved by the post-scan evidence
        # when Stage 3 leaves original-arm64 compatibility undecided.
        if name in frozen and "baseline_kind" not in frozen[name]:
            row.pop("baseline_kind", None)
            row.pop("default_baseline", None)
    if frozen != current:
        raise WorkspaceError("Selection changed the confirmed workload or acceptance conditions")
    allowed = {(item["id"], item["workload"], item["kind"]): item["reason"] for item in scope.get("decisions", [])}
    for item in policy.get("exceptions", []):
        key = item["decision"], item["workload"], item["kind"]
        if allowed.get(key) != item["reason"]:
            raise WorkspaceError("Performance exception is not covered by the frozen Stage 3 decision")
    return policy


def variant_name(candidate_id, revision):
    return f"{candidate_id}.r{revision}"


def performance_proposal(workspace, proposal, selection, task_plan):
    scope_ref = (task_plan or {}).get("performance_scope")
    if scope_ref is None:
        if {"performance_policy", "performance_comparisons"} & selection.keys():
            raise WorkspaceError("Seal the performance scope in the active task plan")
        if any(check.get("intent") for check in proposal["required_checks"]):
            raise WorkspaceError("Performance intents require a sealed performance scope")
        return
    policy_ref = selection.get("performance_policy")
    if not isinstance(policy_ref, dict):
        raise WorkspaceError("Selection needs the policy for its sealed performance scope")
    policy = sealed_policy(workspace, scope_ref, policy_ref)
    checks = {item["id"]: item for item in proposal["required_checks"]}
    required = {row["default_check"] for row in policy["workloads"] if "default_check" in row}
    for name in required & checks.keys():
        if checks[name]["kind"] != "performance" or checks[name].get("intent") != "public_default":
            raise WorkspaceError("A production default check cannot use forced comparison evidence: " + name)
    if any(check.get("intent") == "public_default" and check["id"] not in required for check in checks.values()):
        raise WorkspaceError("Default performance checks must belong to a sealed workload")

    allowed = {variant_name(item["candidate_id"], item["revision"])
               for item in (*proposal["candidates"], *proposal["excluded"])}
    compared = selection.get("performance_comparisons", [])
    if not isinstance(compared, list):
        raise WorkspaceError("Expected a list of archived comparison receipts")
    references = []
    for item in compared:
        if set(item) != {"replay", "receipt"}:
            raise WorkspaceError("Comparison evidence must identify its candidate replay and measurement")
        replay_path = verify_ref(workspace, item["replay"])
        archive = read_json(replay_path)
        name = variant_name(archive["candidate_id"], archive["revision"])
        canonical = PurePosixPath("reports/plan9-candidates", archive["candidate_id"], str(archive["revision"]), "replay.json")
        if (name not in allowed or item["replay"]["path"] != canonical.as_posix()
                or archive["base_commit"] != proposal["base_commit"]
                or item["receipt"] in references):
            raise WorkspaceError("Comparison refers to a different or duplicate candidate archive")
        verify_ref(workspace, item["receipt"])
        references.append(item["receipt"])
    proposal.update(performance_scope=scope_ref, performance_policy=policy_ref, performance_comparisons=compared)
    if "baseline" in task_plan:
        proposal["baseline"] = task_plan["baseline"]


def archived_comparisons(workspace, proposal, policy):
    # The receipt reader and parsers are shared with the existing same-entry checks.
    from plan9_verify import checked_same_entry, entry_spec, performance_summary, read_entry_receipt

    by_id = {row["id"]: row for row in policy["workloads"]}
    comparisons, contexts = [], {}
    observed = set()
    for item in proposal["performance_comparisons"]:
        archive = read_json(verify_ref(workspace, item["replay"]))
        summary, evidence = read_entry_receipt(workspace, item["receipt"])
        receipt = summary["same_entry"]
        frozen = entry_spec(workspace, receipt["spec"])
        if (frozen.get("comparison", {}).get("purpose") != "selection"
                or not archive["differential_tests"]
                or not set(archive["differential_tests"]) <= set(frozen.get("differential_tests", []))):
            raise WorkspaceError("Selection comparisons require the archived differential tests in both modes")
        checked_same_entry(workspace, summary, evidence, result_tree=archive["result_tree"],
                           go_sha256=archive["toolchain"]["binary_sha256"],
                           expected={key: archive[key] for key in ("candidate_id", "revision")})
        frozen_inputs = {entry["archived"]["sha256"] for entry in archive["validation_inputs"]}
        rows = performance_summary(summary, evidence)["measurements"]
        variant_id = variant_name(archive["candidate_id"], archive["revision"])
        compared_candidate = False
        for workload, row in zip(frozen["workloads"], rows):
            expected = by_id.get(workload["id"])
            if expected is None or workload["input"]["sha256"] not in frozen_inputs:
                raise WorkspaceError("Comparison uses a workload outside the confirmed scope or archive")
            check_work(workload, row, expected)
            context = (receipt["host"], receipt["go_sha256"], receipt["sampling"]["benchtime"])
            if contexts.setdefault(workload["id"], context) != context:
                raise WorkspaceError("Selection comparisons must use the same native host, Go and duration")
            baseline, candidate = (workload["modes"][mode] for mode in ("baseline", "candidate"))
            if any(mode["variant"] not in expected["eligible_variants"]
                    or (mode["variant"] in expected["scalar_variants"]) != (mode["route"] in SCALAR_ROUTES)
                    for mode in (baseline, candidate)):
                raise WorkspaceError("Comparison uses a mislabeled scalar or ineligible variant")
            if baseline["variant"] == candidate["variant"]:
                # Both settings actually took the same guarded path on this input.
                # Its activation is verified, but its timing cannot rank two variants.
                continue
            if variant_id not in (baseline["variant"], candidate["variant"]):
                raise WorkspaceError("Comparison did not exercise its archived candidate")
            compared_candidate = True
            comparisons.append({
                "workload": workload["id"], "entry": row["entry"], "input_sha256": workload["input"]["sha256"],
                "conditions": row["conditions"], "baseline_variant": baseline["variant"],
                "candidate_variant": candidate["variant"], "baseline_ns": row["baseline_ns_per_op"],
                "candidate_ns": row["candidate_ns_per_op"], "significant": row["significant"],
            })
            observed.update((baseline["variant"], candidate["variant"]))
        if not compared_candidate:
            raise WorkspaceError("Selection receipt needs a comparison exercising its archived candidate")
    return comparisons, observed, contexts


def check_work(measured, result, workload, *, default=False):
    benchmark = workload.get("default_benchmark", workload["benchmark"]) if default else workload["benchmark"]
    entry = workload.get("default_entry", workload["entry"]) if default else workload["entry"]
    if (result["entry"] != entry or result["conditions"] != workload["conditions"]
            or measured["input"]["sha256"] != workload["input_sha256"]):
        raise WorkspaceError("Performance evidence differs from its sealed workload: " + workload["id"])
    if (result["benchmark"] != benchmark or measured["unit"] != workload["unit"]
            or measured["work_per_op"] != workload["work_per_op"]):
        raise WorkspaceError("Measured workload changed its benchmark name, unit or work per operation")


def production_defaults(proposal, checks, policy, contexts):
    expected = {row["id"]: row for row in policy["workloads"]}
    excluded = {variant_name(row["candidate_id"], row["revision"]) for row in proposal["excluded"]}
    defaults = []
    for check in checks:
        summary = check.get("summary", {})
        if "default_entry" not in summary:
            continue
        evidence = summary["default_entry"]
        for workload, row in zip(evidence["workloads"], summary["measurements"]):
            rule = expected.get(workload["id"])
            variant = workload["variant"]
            if rule is None or variant in excluded:
                raise WorkspaceError("Default entry exercised an excluded variant or unknown workload")
            if workload["id"] in contexts:
                host, go, _ = contexts[workload["id"]]
                if (evidence["host"], evidence["go_sha256"]) != (host, go):
                    raise WorkspaceError("Default entry must use the same native host and Go as selection")
            check_work(workload, row, rule, default=True)
            if (variant in rule["scalar_variants"]) != (workload["route"] in SCALAR_ROUTES):
                raise WorkspaceError("Default entry measured a mislabeled scalar variant")
            baseline = workload.get("baseline")
            if baseline and baseline["kind"] == "original_arm64" and baseline["tree"] != proposal["base_tree"]:
                raise WorkspaceError("Original-arm64 comparison did not use the original project tree")
            defaults.append({
                "workload": workload["id"], "entry": row["entry"], "input_sha256": workload["input"]["sha256"],
                "conditions": row["conditions"], "check_id": check["id"], "variant": variant,
                "baseline_kind": row["baseline"], "candidate_ns": row["candidate_ns_per_op"],
                "production_default": True,
                **({"baseline_identity": row["baseline_identity"], "baseline_ns": row["baseline_ns_per_op"],
                    "significant": row["significant"], "baseline_binary": baseline.get("binary"),
                    "go_sha256": evidence.get("go_sha256")} if baseline else {}),
            })
    return defaults


def performance_selection(workspace, proposal, checks):
    policy = sealed_policy(workspace, proposal["performance_scope"], proposal["performance_policy"])
    comparisons, observed, contexts = archived_comparisons(workspace, proposal, policy)
    defaults = production_defaults(proposal, checks, policy, contexts)
    if "baseline" in proposal:
        original = next(row for row in read_json(verify_ref(workspace, proposal["baseline"]))["results"]
                        if row["role"] == "original")
        measured = {(row["id"], row["entry"]) for row in original.get("workloads", [])}
        for default in defaults:
            if default["baseline_kind"] == "original_arm64":
                if (original["status"] != "measured" or default["baseline_binary"] != original["binary"]
                        or default["go_sha256"] != original["go"]["sha256"]):
                    raise WorkspaceError("Final original ARM64 comparison needs the archived original build and Go")
            elif (default["workload"], default["entry"]) in measured:
                raise WorkspaceError("Use the measured original ARM64 baseline for the final default workload")
    verdict = evaluate_policy(policy, comparisons, defaults)
    workloads = {row["id"]: row for row in policy["workloads"]}
    selected = {variant_name(row["candidate_id"], row["revision"]) for row in proposal["candidates"]}
    for outcome in verdict["workloads"]:
        name = outcome["id"]
        issues = {row["code"] for row in outcome["issues"]}
        eligible = selected & set(workloads[name]["eligible_variants"])
        if outcome["default"] in eligible:
            # A partial patch can retain an incumbent while an opportunity is pending.
            # It cannot introduce a default that already lost a measured comparison.
            for issue in outcome["issues"]:
                if issue["code"] == "mandatory_route_not_deployed" and issue["faster_variants"]:
                    issue["status"] = outcome["status"] = verdict["status"] = "fail"
        if eligible and ("missing_production_default" in issues or (
                outcome["default"] in eligible and issues & {"missing_critical_baseline", "critical_regression_inconclusive"}
        )):
            issue = {"code": "selected_route_lacks_default_evidence", "status": "fail", "workload": name}
            outcome["issues"].append(issue)
            outcome["status"] = verdict["status"] = "fail"
            verdict["issues"].append(issue)
    # A structural archive must not conceal a measured but unselected opportunity.
    expected = {
        variant_name(row["candidate_id"], row["revision"])
        for row in proposal["excluded"] if row.get("status") == "tested_not_selected"
    }
    expected.update(selected)
    for variant in sorted(expected - observed - {row["variant"] for row in defaults}):
        verdict["issues"].append({"code": "missing_candidate_selection_evidence", "status": "partial",
                                  "variant": variant})
        if verdict["status"] == "pass":
            verdict["status"] = "partial"
    return verdict


def delivery_completion(proposal, verification):
    if verification.get("performance_selection", {}).get("status") == "partial":
        return "partial"
    return proposal.get("completion")
