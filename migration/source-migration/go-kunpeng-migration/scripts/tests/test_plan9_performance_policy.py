import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plan9_performance_policy import evaluate_policy, validate_policy
from plan9_workspace import WorkspaceError


INPUT = "1" * 64


def policy(**fields):
    row = {
        "id": "document", "entry": "scan", "default_entry": "Search",
        "input_sha256": INPUT, "conditions": "32 KiB, GOMAXPROCS=1",
        "role": "representative", "critical": True,
        "best_scalar": "go@1", "scalar_variants": ["go@1"],
        "eligible_variants": ["go@1", "sve@1"],
        "default_check": "public-default", "baseline_kind": "original_arm64",
        "default_baseline": "original-v1",
        **fields,
    }
    return {"schema_version": 1, "workloads": [row]}


def comparison(**fields):
    return {
        "workload": "document", "entry": "scan", "input_sha256": INPUT,
        "conditions": "32 KiB, GOMAXPROCS=1", "baseline_variant": "go@1",
        "candidate_variant": "sve@1", "baseline_ns": "100.01", "candidate_ns": "78.99",
        "significant": True, **fields,
    }


def production(**fields):
    return {
        "workload": "document", "entry": "Search", "input_sha256": INPUT,
        "conditions": "32 KiB, GOMAXPROCS=1", "check_id": "public-default",
        "variant": "go@1", "baseline_kind": "original_arm64", "baseline_identity": "original-v1",
        "baseline_ns": 100, "candidate_ns": 100, "significant": False,
        "production_default": True, **fields,
    }


def recorded_codes(result):
    return [issue["code"] for issue in result["issues"]]


class PerformancePolicyTests(unittest.TestCase):
    def test_every_resolvable_gain_requires_the_faster_route(self):
        for elapsed in ("99.99999999999999999999999999999999", "99", "80", "79.99"):
            with self.subTest(elapsed=elapsed):
                evidence = [comparison(baseline_ns="100", candidate_ns=elapsed)]
                result = evaluate_policy(policy(), evidence, [production()])
                self.assertEqual(["sve@1"], result["workloads"][0]["required_routes"])
                self.assertEqual(["mandatory_route_not_deployed"], recorded_codes(result))
                self.assertEqual("partial", result["status"])
                self.assertEqual("pass", evaluate_policy(policy(), evidence, [production(variant="sve@1")])["status"])

    def test_scalar_win_is_binding_in_either_comparison_orientation(self):
        evidence = [
            comparison(baseline_ns=100, candidate_ns=101),
            comparison(baseline_variant="sve@1", baseline_ns=101, candidate_variant="go@1", candidate_ns=100),
        ]
        for pair in evidence:
            with self.subTest(pair=pair):
                result = evaluate_policy(policy(), [pair], [production(variant="sve@1")])
                self.assertEqual(["go@1"], result["workloads"][0]["required_routes"])
                self.assertEqual(["mandatory_route_not_deployed"], recorded_codes(result))
                self.assertEqual("pass", evaluate_policy(policy(), [pair], [production()])["status"])

    def test_significantly_faster_default_satisfies_required_route(self):
        result = evaluate_policy(policy(), [comparison()], [production(variant="sve@1")])
        self.assertEqual("pass", result["status"])
        self.assertEqual("sve@1", result["workloads"][0]["default"])

    def test_only_representative_loads_rank_routes(self):
        cases = [
            (policy(role="diagnostic"), comparison()),
            (policy(role="boundary"), comparison()),
        ]
        for contract, measured in cases:
            with self.subTest(contract=contract, significant=measured["significant"]):
                result = evaluate_policy(contract, [measured], [production()])
                self.assertEqual("pass", result["status"])
                self.assertEqual([], result["workloads"][0]["required_routes"])

    def test_noise_or_equal_times_allow_either_measured_default(self):
        for pair in (comparison(significant=False), comparison(baseline_ns=99, candidate_ns="99.00")):
            for variant in ("go@1", "sve@1"):
                with self.subTest(pair=pair, variant=variant):
                    result = evaluate_policy(policy(), [pair], [production(variant=variant)])
                    self.assertEqual("pass", result["status"])
                    self.assertEqual(["go@1", "sve@1"], result["workloads"][0]["required_routes"])

    def test_requires_direct_best_scalar_peer_measurement(self):
        contract = policy(scalar_variants=["go@1", "asm@1"], eligible_variants=["go@1", "asm@1", "sve@1"])
        wrong_peer = comparison(baseline_variant="asm@1")
        result = evaluate_policy(contract, [wrong_peer, comparison()], [production(variant="sve@1")])
        self.assertEqual("partial", result["status"])
        self.assertEqual([], result["workloads"][0]["required_routes"])
        self.assertEqual(["missing_comparison"], recorded_codes(result))
        faster = comparison(baseline_variant="asm@1", candidate_variant="go@1",
                            baseline_ns=95, candidate_ns=100)
        result = evaluate_policy(contract, [comparison(), faster], [production(variant="sve@1")])
        self.assertEqual("fail", result["status"])
        self.assertEqual(["inferior_scalar_baseline"], recorded_codes(result))
        slower = dict(faster, baseline_ns=105)
        result = evaluate_policy(contract, [comparison(), slower], [production(variant="sve@1")])
        self.assertEqual("pass", result["status"])

    def test_regression_on_actual_critical_default_is_checked_separately(self):
        contract = policy(max_regression="0.01")
        evidence = [comparison()]
        exact = production(variant="sve@1", candidate_ns="101", significant=True)
        self.assertEqual("pass", evaluate_policy(contract, evidence, [exact])["status"])
        beyond = dict(exact, candidate_ns="101.00001")
        result = evaluate_policy(contract, evidence, [beyond])
        self.assertEqual("fail", result["status"])
        self.assertEqual(["critical_regression"], recorded_codes(result))
        unresolved = dict(beyond, significant=False)
        result = evaluate_policy(contract, evidence, [unresolved])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["critical_regression_inconclusive"], recorded_codes(result))

    def test_exception_records_scope_without_overriding_selection_or_critical_limit(self):
        contract = policy()
        contract["exceptions"] = [
            {"workload": "document", "kind": "mandatory_selection", "decision": "review-1", "reason": "no safe guard"},
            {"workload": "document", "kind": "critical_regression", "decision": "review-2", "reason": "keep the limit"},
        ]
        result = evaluate_policy(contract, [comparison()], [production(candidate_ns=102, significant=True)])
        self.assertEqual("fail", result["status"])
        self.assertEqual(["critical_regression", "mandatory_route_not_deployed"], recorded_codes(result))
        self.assertEqual("review-1", result["issues"][1]["exception"]["decision"])

    def test_explicitly_absolute_public_sample_preserves_its_scope(self):
        contract = policy(baseline_kind="absolute")
        row = contract["workloads"][0]
        del row["default_baseline"]
        evidence = production(variant="sve@1", baseline_kind="absolute", candidate_ns=32.5)
        del evidence["baseline_identity"], evidence["baseline_ns"]
        result = evaluate_policy(contract, [comparison()], [evidence])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["missing_critical_baseline"], recorded_codes(result))
        self.assertEqual("32.5", result["issues"][0]["candidate_ns"])
        row["critical"] = False
        self.assertEqual("pass", evaluate_policy(contract, [comparison()], [evidence])["status"])

    def test_measurements_need_the_actual_default_and_the_frozen_workload(self):
        for evidence in (
            production(variant="sve@1", production_default=False),
            production(variant="sve@1", check_id="unchecked"),
            production(variant="sve@1", baseline_identity="another"),
            production(variant="sve@1", entry="scan"),
        ):
            with self.subTest(evidence=evidence):
                with self.assertRaises(WorkspaceError):
                    evaluate_policy(policy(), [comparison()], [evidence])
        result = evaluate_policy(policy(), [comparison()], [])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["missing_production_default"], recorded_codes(result))
        for evidence in (
            comparison(input_sha256="2" * 64), comparison(conditions="different timing"),
            comparison(baseline_ns=0), comparison(candidate_ns="NaN"), comparison(significant="true"),
        ):
            with self.subTest(evidence=evidence):
                with self.assertRaises(WorkspaceError):
                    evaluate_policy(policy(), [evidence], [production()])

    def test_multiple_scalar_beaters_need_a_direct_finalist_comparison(self):
        contract = policy(eligible_variants=["go@1", "sve@1", "neon@1"])
        evidence = [comparison(), comparison(candidate_variant="neon@1", candidate_ns=70)]
        result = evaluate_policy(contract, evidence, [production(variant="sve@1")])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["missing_finalist_comparison"], recorded_codes(result))
        head_to_head = comparison(baseline_variant="sve@1", baseline_ns=79,
                                  candidate_variant="neon@1", candidate_ns=70)
        result = evaluate_policy(contract, evidence + [head_to_head], [production(variant="sve@1")])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["mandatory_route_not_deployed"], recorded_codes(result))
        self.assertEqual(["neon@1"], result["workloads"][0]["required_routes"])
        self.assertEqual("pass", evaluate_policy(contract, evidence + [head_to_head],
                                                [production(variant="neon@1")])["status"])

    def test_noise_is_not_transitive_and_only_selected_finalist_needs_comparisons(self):
        contract = policy(eligible_variants=["go@1", "sve@1", "neon@1", "slow@1"])
        evidence = [comparison(significant=False), comparison(candidate_variant="neon@1", significant=False),
                    comparison(candidate_variant="slow@1", candidate_ns=110)]
        self.assertEqual("pass", evaluate_policy(contract, evidence, [production()])["status"])
        result = evaluate_policy(contract, evidence, [production(variant="neon@1")])
        self.assertEqual(["missing_finalist_comparison"], recorded_codes(result))
        self.assertEqual("sve@1", result["issues"][0]["alternative"])
        evidence.append(comparison(baseline_variant="neon@1", significant=False))
        self.assertEqual("pass", evaluate_policy(contract, evidence, [production(variant="neon@1")])["status"])

    def test_conflicting_comparisons_cannot_promote_a_route(self):
        contract = policy(eligible_variants=["go@1", "sve@1", "neon@1"])
        evidence = [comparison(), comparison(candidate_variant="neon@1", candidate_ns=110),
                    comparison(baseline_variant="sve@1", candidate_variant="neon@1")]
        result = evaluate_policy(contract, evidence, [production(variant="neon@1")])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["conflicting_comparisons"], recorded_codes(result))
        self.assertEqual([], result["workloads"][0]["required_routes"])

    def test_cycle_among_beaten_routes_does_not_require_retesting(self):
        contract = policy(eligible_variants=["go@1", "sve@1", "neon@1", "alternate@1"])
        evidence = [comparison(), comparison(candidate_variant="neon@1", candidate_ns=110),
                    comparison(candidate_variant="alternate@1"),
                    comparison(baseline_variant="sve@1", candidate_variant="neon@1"),
                    comparison(baseline_variant="sve@1", candidate_variant="alternate@1")]
        result = evaluate_policy(contract, evidence, [production(variant="alternate@1")])
        self.assertEqual("pass", result["status"])
        self.assertEqual(["alternate@1"], result["workloads"][0]["required_routes"])

    def test_missing_unrelated_comparison_does_not_hide_known_slower_default(self):
        contract = policy(eligible_variants=["go@1", "sve@1", "neon@1"])
        result = evaluate_policy(contract, [comparison(baseline_ns=99, candidate_ns=100)],
                                 [production(variant="sve@1")])
        self.assertEqual("partial", result["status"])
        self.assertEqual(["missing_comparison", "mandatory_route_not_deployed"], recorded_codes(result))
        self.assertEqual(["go@1"], result["issues"][1]["faster_variants"])
        self.assertEqual([], result["workloads"][0]["required_routes"])

    def test_unresolved_cycle_preserves_independent_evidence_of_a_slower_default(self):
        cycle = ["a@1", "b@1", "c@1"]
        contract = policy(eligible_variants=["go@1", "slow@1", *cycle])
        evidence = [comparison(candidate_variant="slow@1", candidate_ns=110)]
        evidence.extend(comparison(candidate_variant=variant, significant=False) for variant in cycle)
        evidence.extend(comparison(baseline_variant=left, candidate_variant=right)
                        for left, right in zip(cycle, cycle[1:] + cycle[:1]))
        result = evaluate_policy(contract, evidence, [production(variant="slow@1")])
        self.assertEqual(["conflicting_comparisons", "mandatory_route_not_deployed"], recorded_codes(result))
        self.assertEqual(cycle, result["issues"][0]["unresolved_variants"])
        self.assertEqual(["go@1"], result["issues"][1]["faster_variants"])

    def test_distinct_loads_can_deploy_different_actual_routes(self):
        contract = policy()
        extra = dict(contract["workloads"][0], id="short", input_sha256="2" * 64)
        contract["workloads"].append(extra)
        local = [comparison(), comparison(workload="short", input_sha256="2" * 64, candidate_ns=120)]
        deployed = [production(variant="sve@1"), production(workload="short", input_sha256="2" * 64)]
        result = evaluate_policy(contract, local, deployed)
        self.assertEqual("pass", result["status"])
        self.assertEqual(["sve@1", "go@1"], [row["default"] for row in result["workloads"]])

    def test_invalid_schema_is_not_silently_accepted(self):
        for contract in (
            policy(role="unknown"), policy(critical=1), policy(max_regression="Infinity"),
            policy(scalar_variants=["go@1", "go@1"]), policy(scalar_variants=["sve@1"]),
            policy(default_check=None), policy(input_sha256="not-digest"),
            {"schema_version": True, "workloads": []},
            dict(policy(), exceptions=[{"workload": "other", "kind": "mandatory_selection",
                                        "decision": "review-1", "reason": "not in scope"}]),
        ):
            with self.subTest(contract=contract):
                with self.assertRaises(WorkspaceError):
                    validate_policy(contract)


if __name__ == "__main__":
    unittest.main()
