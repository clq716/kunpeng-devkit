"""Exercise performance selection and patch admission using isolated fixture evidence."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True

import migration_report_patch
import plan9_patch_gate as patch_gate
import plan9_performance_gate as performance_gate
import plan9_verify as verifier
from plan9_optimization_geomean import from_verified_delivery
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


ARM64_FIXTURE = b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0synthetic"
HOST = {"system": "Linux", "machine": "aarch64", "node": "fixture", "release": "fixture"}
BENCHMARK = "BenchmarkCopy/public"


class PerformanceGateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="plan9-performance-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source"
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.ws = Workspace(self.root, self.repo)
        self.ws.git("config", "core.autocrlf", "false")
        self.ws.git("config", "user.name", "Isolated fixture")
        self.ws.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "go.mod").write_text("module example.com/fixture\n\ngo 1.16\n", encoding="utf-8")
        (self.repo / "entry.go").write_text("package fixture\n", encoding="utf-8")
        self.ws.git("add", ".")
        self.ws.git("commit", "-qm", "base")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.tree = self.ws.commit_tree(self.base)
        self.input = self.root / "payload.txt"
        self.input.write_bytes(b"fixed work")
        self.fixture = ref(self.ws, self.input)
        self.conditions = "Fixed input, one process"
        self.scope_workload = {
            "id": "document", "entry": "copyLocal", "default_entry": "Copy",
            "input_sha256": self.fixture["sha256"], "conditions": self.conditions,
            "unit": "bytes", "work_per_op": 10, "benchmark": "BenchmarkCopy/local",
            "default_benchmark": BENCHMARK, "role": "representative", "critical": True,
            "default_check": "default", "baseline_kind": "original_arm64", "default_baseline": "original",
        }
        self.baseline = "go"
        self.optimized = performance_gate.variant_name("copy", 2)
        self.check = {"id": "default", "kind": "performance", "intent": "public_default"}
        self.builds = [{"id": "amd64", "kind": "amd64_build"}, {"id": "arm64", "kind": "arm64_build"}]

    def save(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, data)
        return ref(self.ws, path)

    def artifacts(self, *, workload=None, optimized=True):
        workload = workload or self.scope_workload
        scope = self.save("scope.json", {"schema_version": 1, "workloads": [workload]})
        eligible = [self.baseline, self.optimized] if optimized else [self.baseline]
        policy = self.save("policy.json", {"schema_version": 1, "workloads": [{
            **workload, "best_scalar": self.baseline, "scalar_variants": [self.baseline],
            "eligible_variants": eligible,
        }]})
        return scope, policy

    def proposal(self):
        return {
            "base_commit": self.base, "base_tree": self.tree,
            "candidates": [], "excluded": [], "required_checks": [deepcopy(self.check)],
        }

    def replay(self, filename="reports/plan9-candidates/copy/2/replay.json", **changes):
        return self.save(filename, {"schema_version": 1, "status": "recorded", "base_commit": self.base,
                                    "result_tree": self.tree, "candidate_id": "copy", "revision": 2,
                                    "differential_tests": ["TestOracle"], "validation_inputs": [{"archived": self.fixture}],
                                    "toolchain": {"binary_sha256": "a" * 64}, **changes})

    def test_proposal_requires_scope_and_does_not_allow_posthoc_workload_edits(self):
        scope, policy = self.artifacts()
        with self.assertRaisesRegex(WorkspaceError, "Seal the performance scope"):
            performance_gate.performance_proposal(self.ws, self.proposal(), {"performance_policy": policy}, {})
        with self.assertRaisesRegex(WorkspaceError, "needs the policy"):
            performance_gate.performance_proposal(self.ws, self.proposal(), {}, {"performance_scope": scope})
        for index, change in enumerate((
            {"critical": False}, {"max_regression": 0.02}, {"input_sha256": "2" * 64},
            {"work_per_op": 100}, {"default_benchmark": "BenchmarkRenamed"},
        )):
            with self.subTest(change=change):
                stale = read_json(self.root / policy["path"])
                stale["workloads"][0].update(change)
                alternate = self.save(f"altered-policy-{index}.json", stale)
                with self.assertRaisesRegex(WorkspaceError, "changed the confirmed workload"):
                    performance_gate.performance_proposal(self.ws, self.proposal(), {"performance_policy": alternate},
                                                          {"performance_scope": scope})
        proposal = self.proposal()
        proposal["required_checks"][0]["intent"] = "entry_selection"
        with self.assertRaisesRegex(WorkspaceError, "production default"):
            performance_gate.performance_proposal(self.ws, proposal, {"performance_policy": policy},
                                                  {"performance_scope": scope})

    def test_stage3_scope_rejects_missing_workload_fields(self):
        for omitted in ("unit", "work_per_op", "benchmark", "critical", "default_check"):
            with self.subTest(omitted=omitted):
                workload = {key: value for key, value in self.scope_workload.items() if key != omitted}
                scope = self.save(f"missing-{omitted}.json", {"schema_version": 1, "workloads": [workload]})
                with self.assertRaises(WorkspaceError):
                    performance_gate.validate_performance_scope(self.ws, scope)

    def test_canonical_comparison_uses_the_declared_archive_revision(self):
        scope, policy = self.artifacts()
        archive = self.replay()
        measure = self.save("receipt-placeholder.json", {"fixture": True})
        proposal = self.proposal()
        proposal["candidates"].append({"candidate_id": "copy", "revision": 2, "replay": archive})
        registered = {"replay": archive, "receipt": measure}
        selection = {"performance_policy": policy, "performance_comparisons": [registered]}
        performance_gate.performance_proposal(self.ws, proposal, selection, {"performance_scope": scope})
        self.assertEqual(proposal["performance_comparisons"], [registered])
        self.assertEqual(proposal["performance_policy"], policy)
        self.assertEqual(proposal["performance_scope"], scope)
        misplaced = self.replay("archive-alias.json")
        for refs in ([{**registered, "replay": misplaced}], [registered, registered]):
            with self.subTest(refs=refs), self.assertRaisesRegex(WorkspaceError, "different or duplicate"):
                performance_gate.performance_proposal(self.ws, proposal, {**selection, "performance_comparisons": refs},
                                                      {"performance_scope": scope})
        (self.root / archive["path"]).unlink()
        stale = self.replay(base_commit="a" * 40)
        with self.assertRaisesRegex(WorkspaceError, "different or duplicate"):
            performance_gate.performance_proposal(self.ws, proposal,
                                                  {**selection, "performance_comparisons": [{**registered, "replay": stale}]},
                                                  {"performance_scope": scope})

    def test_policy_exception_must_match_confirmed_stage3_decision(self):
        scope, policy = self.artifacts()
        raw = read_json(self.root / policy["path"])
        raw["exceptions"] = [{"workload": "document", "kind": "mandatory_selection", "decision": "unrecorded",
                              "reason": "No tested dispatch avoids the regression."}]
        exception = self.save("unconfirmed-exception.json", raw)
        with self.assertRaisesRegex(WorkspaceError, "frozen Stage 3 decision"):
            performance_gate.sealed_policy(self.ws, scope, exception)

    def default_summary(self, variant=None, **changes):
        rule = self.scope_workload
        variant = variant or self.optimized
        workload = {
            "id": rule["id"], "input": self.fixture, "route": "go" if variant == self.baseline else "sve",
            "variant": variant, "unit": rule["unit"], "work_per_op": rule["work_per_op"],
            "baseline": {"kind": "original_arm64", "tree": self.tree},
        }
        return {"id": "default", "summary": {
            "default_entry": {"workloads": [workload], "host": dict(HOST), "go_sha256": "a" * 64},
            "measurements": [{"entry": "Copy", "benchmark": BENCHMARK, "conditions": self.conditions,
                              "baseline": "original_arm64", "baseline_identity": "original",
                              "candidate_ns_per_op": 90, "baseline_ns_per_op": 100, "significant": True,
                              **changes}],
        }}

    def trusted_comparison(self, candidate_ns=99.5):
        return ([{"workload": "document", "entry": "copyLocal", "input_sha256": self.fixture["sha256"],
                  "conditions": self.conditions, "baseline_variant": self.baseline, "candidate_variant": self.optimized,
                  "baseline_ns": 100, "candidate_ns": candidate_ns, "significant": True}],
                {self.baseline, self.optimized}, {"document": (HOST, "a" * 64, "100ms")})

    def test_original_comparison_requires_the_archived_original_binary(self):
        scope, policy = self.artifacts()
        original = {"role": "original", "status": "unavailable"}
        baseline = self.save("unavailable-baseline.json", {"results": [original]})
        base = {**self.proposal(), "performance_scope": scope, "performance_policy": policy}
        check = self.default_summary()
        with patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison()):
            with self.assertRaisesRegex(WorkspaceError, "archived original build"):
                performance_gate.performance_selection(self.ws, {**base, "baseline": baseline}, [check])
            original["status"] = "measured"
            original["binary"] = self.fixture
            original["go"] = {"sha256": "a" * 64}
            measured = self.save("measured-baseline.json", {"results": [original]})
            with self.assertRaisesRegex(WorkspaceError, "archived original build"):
                performance_gate.performance_selection(self.ws, {**base, "baseline": measured}, [check])
            check["summary"]["default_entry"]["workloads"][0]["baseline"]["binary"] = self.fixture
            self.assertEqual(performance_gate.performance_selection(
                self.ws, {**base, "baseline": measured}, [check])["status"], "pass")

    def test_default_activation_and_real_comparator_are_used_for_selection(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy)
        with patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison()):
            verdict = performance_gate.performance_selection(self.ws, proposal, [self.default_summary()])
            self.assertEqual(verdict["status"], "pass")
            self.assertEqual(verdict["workloads"][0]["default"], self.optimized)
            verdict = performance_gate.performance_selection(self.ws, proposal,
                                                             [self.default_summary(self.baseline)])
            self.assertEqual(verdict["status"], "partial")
            self.assertEqual(verdict["issues"][0]["code"], "mandatory_route_not_deployed")
            verdict = performance_gate.performance_selection(self.ws, proposal,
                                                             [self.default_summary(candidate_ns_per_op=110)])
            self.assertEqual(verdict["status"], "fail")
            self.assertEqual(verdict["issues"][0]["code"], "critical_regression")

    def test_optimization_geomean_uses_only_the_final_default(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy,
                        driver_summary_version=1, result_tree=self.tree)
        default = self.default_summary(self.baseline, candidate_ns_per_op=110)
        default["summary"]["artifact"] = self.save("default-summary.json", default["summary"])
        trial = {"id": "trial", "summary": {"same_entry": True, "measurements": [
            {"baseline_ns_per_op": 100, "candidate_ns_per_op": 1},
        ]}}
        result = from_verified_delivery(self.ws, proposal, {"checks": [trial, default]})
        self.assertEqual(result["result_tree"], self.tree)
        self.assertEqual(result["status"], "complete")
        group, = result["groups"]
        self.assertAlmostEqual(group["geomean_speedup"], 100 / 110)
        self.assertEqual(group["workloads"][0]["variant"], self.baseline)

    def test_default_evidence_must_match_original_tree_host_and_work(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy)
        for section, key, value, error in (
            ("default", "go_sha256", "b" * 64, "same native host and Go"),
            ("default", "host", {**HOST, "node": "unmatched"}, "same native host and Go"),
            ("workload", "unit", "records", "unit or work"),
            ("workload", "work_per_op", 11, "unit or work"),
            ("workload", "route", "scalar", "mislabeled scalar"),
            ("baseline", "tree", "b" * 40, "original project tree"),
            ("timing", "benchmark", "BenchmarkOther", "benchmark name"),
        ):
            check = self.default_summary()
            detail = check["summary"]["default_entry"]
            row = detail["workloads"][0]
            sections = {"default": detail, "workload": row, "baseline": row["baseline"],
                        "timing": check["summary"]["measurements"][0]}
            sections[section][key] = value
            with self.subTest(section=section, key=key), \
                    patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison()), \
                    self.assertRaisesRegex(WorkspaceError, error):
                performance_gate.performance_selection(self.ws, proposal, [check])

    def test_final_default_cannot_ignore_a_measured_original_baseline(self):
        workload = dict(self.scope_workload, baseline_kind="absolute")
        del workload["default_baseline"]
        scope, policy = self.artifacts(workload=workload, optimized=False)
        baseline = self.save("baseline.json", {"results": [
            {"role": "original", "status": "measured", "workloads": [{"id": "document", "entry": "Copy"}]},
        ]})
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy,
                        performance_comparisons=[], baseline=baseline)
        check = self.default_summary(self.baseline, baseline="absolute")
        del check["summary"]["default_entry"]["workloads"][0]["baseline"]
        with self.assertRaisesRegex(WorkspaceError, "measured original ARM64 baseline"):
            performance_gate.performance_selection(self.ws, proposal, [check])

    def test_excluded_variant_cannot_be_production_default_or_hide_measurement(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy,
                        excluded=[{"candidate_id": "copy", "revision": 2, "status": "tested_not_selected"}])
        with patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison()):
            with self.assertRaisesRegex(WorkspaceError, "excluded variant"):
                performance_gate.performance_selection(self.ws, proposal, [self.default_summary()])
        with patch.object(performance_gate, "archived_comparisons", return_value=([], set(), {})):
            verdict = performance_gate.performance_selection(self.ws, proposal, [self.default_summary(self.baseline)])
            self.assertEqual(verdict["status"], "partial")
            self.assertIn({"code": "missing_candidate_selection_evidence", "status": "partial",
                           "variant": self.optimized}, verdict["issues"])

    def test_selected_candidate_requires_default_evidence_before_delivery(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy,
                        candidates=[{"candidate_id": "copy", "revision": 2}])
        with patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison()):
            verdict = performance_gate.performance_selection(self.ws, proposal, [])
            self.assertEqual("fail", verdict["status"])
            self.assertIn("selected_route_lacks_default_evidence", {item["code"] for item in verdict["issues"]})
            inconclusive = self.default_summary(candidate_ns_per_op=110, significant=False)
            verdict = performance_gate.performance_selection(self.ws, proposal, [inconclusive])
            self.assertEqual("fail", verdict["status"])
            self.assertEqual({"critical_regression_inconclusive", "selected_route_lacks_default_evidence"},
                             {item["code"] for item in verdict["issues"]})
            verdict = performance_gate.performance_selection(self.ws, proposal, [self.default_summary()])
            self.assertEqual("pass", verdict["status"])

    def test_verify_rejects_introducing_a_slower_default_despite_a_public_gain(self):
        scope, policy = self.artifacts()
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy,
                        candidates=[{"candidate_id": "copy", "revision": 2}])
        # The public entry beats the original, but the retained scalar is still
        # 0.5 ns faster than this proposed default at the same selection entry.
        receipt = {"checks": [self.default_summary(candidate_ns_per_op=90)]}
        with patch.object(performance_gate, "archived_comparisons", return_value=self.trusted_comparison(100.5)):
            verifier.evaluate_delivery_performance(self.ws, proposal, receipt)
        self.assertIn("error", receipt)
        outcome = receipt["performance_selection"]
        self.assertEqual((outcome["status"], outcome["workloads"][0]["status"]), ("fail", "fail"))
        issue, = outcome["issues"]
        self.assertEqual((issue["status"], issue["variant"], issue["faster_variants"]),
                         ("fail", self.optimized, [self.baseline]))

    def test_candidate_measurement_uses_archived_differential_and_scope(self):
        scope, policy_ref = self.artifacts()
        policy = performance_gate.sealed_policy(self.ws, scope, policy_ref)
        archive = self.replay()
        measure = self.save("candidate-measurement.json", {"fixture": True})
        proposal = dict(self.proposal(), performance_scope=scope, performance_policy=policy_ref,
                        performance_comparisons=[{"replay": archive, "receipt": measure}])
        measurement = {"same_entry": {"spec": measure, "host": HOST, "go_sha256": "a" * 64,
                                     "sampling": {"benchtime": "100ms"}}}
        spec = {
            "comparison": {"purpose": "selection"}, "differential_tests": ["TestOracle"],
            "workloads": [{"id": "document", "input": self.fixture, "unit": "bytes", "work_per_op": 10,
                           "modes": {"baseline": {"variant": self.baseline, "route": "go"},
                                     "candidate": {"variant": self.optimized, "route": "sve"}}}],
        }
        timing = {"measurements": [{"benchmark": "BenchmarkCopy/local", "entry": "copyLocal",
                                   "conditions": self.conditions, "baseline_ns_per_op": 100,
                                   "candidate_ns_per_op": 99.5, "significant": True}]}
        with patch.object(verifier, "read_entry_receipt", return_value=(measurement, None)), \
                patch.object(verifier, "entry_spec", return_value=spec), \
                patch.object(verifier, "checked_same_entry") as checked, \
                patch.object(verifier, "performance_summary", return_value=timing):
            observed = performance_gate.archived_comparisons(self.ws, proposal, policy)
            self.assertEqual(observed, self.trusted_comparison())
            checked.assert_called_once_with(
                self.ws, measurement, None, result_tree=self.tree, go_sha256="a" * 64,
                expected={"candidate_id": "copy", "revision": 2},
            )
            spec["differential_tests"] = ["TestOther"]
            with self.assertRaisesRegex(WorkspaceError, "archived differential"):
                performance_gate.archived_comparisons(self.ws, proposal, policy)
            spec["differential_tests"] = ["TestOracle"]
            spec["comparison"]["purpose"] = "sve_increment"
            with self.assertRaisesRegex(WorkspaceError, "archived differential"):
                performance_gate.archived_comparisons(self.ws, proposal, policy)
            spec["comparison"]["purpose"] = "selection"
            spec["workloads"][0]["modes"]["baseline"]["route"] = "neon"
            with self.assertRaisesRegex(WorkspaceError, "mislabeled scalar"):
                performance_gate.archived_comparisons(self.ws, proposal, policy)
            spec["workloads"][0]["modes"]["baseline"]["route"] = "go"
            spec["workloads"][0]["input"] = dict(self.fixture, sha256="9" * 64)
            with self.assertRaisesRegex(WorkspaceError, "outside the confirmed scope or archive"):
                performance_gate.archived_comparisons(self.ws, proposal, policy)

    def test_mixed_workloads_may_share_a_fallback_but_only_real_ab_counts(self):
        short_input = self.save("short-input.json", "x")
        archive = self.replay(validation_inputs=[{"archived": item} for item in (self.fixture, short_input)])
        _, policy_ref = self.artifacts()
        policy = read_json(self.root / policy_ref["path"])
        long_rule = policy["workloads"][0]
        short_rule = dict(long_rule, id="short", input_sha256=short_input["sha256"], work_per_op=1,
                          benchmark="BenchmarkCopy/short",
                          role="boundary", critical=False, eligible_variants=[self.baseline])
        policy["workloads"].append(short_rule)
        scalar = {"variant": self.baseline, "route": "go", "value": "off", "test": "TestCopyOff"}
        vector = {"variant": self.optimized, "route": "sve", "value": "on", "test": "TestCopyOn"}
        long = {"id": long_rule["id"], "input": self.fixture, "conditions": self.conditions,
                "unit": long_rule["unit"], "work_per_op": long_rule["work_per_op"],
                "selector": "^BenchmarkCopy$/^local$", "benchmark": long_rule["benchmark"],
                "modes": {"baseline": scalar, "candidate": vector}}
        fallback = {"baseline": scalar, "candidate": dict(scalar, value="on")}
        short = dict(long, id="short", input=short_input, modes=fallback, selector="^BenchmarkCopy$/^short$",
                     benchmark=short_rule["benchmark"], work_per_op=short_rule["work_per_op"])
        spec = {"schema_version": 1, "function_id": "copy", "candidate_id": "copy", "revision": 2,
                "entry": long_rule["entry"], "result_tree": self.tree, "check_id": "selection",
                "switch_env": "COPY_MODE", "comparison": {"purpose": "selection"},
                "differential_tests": ["TestOracle"], "workloads": [long, short]}
        receipt = {"spec": self.save("mixed-spec.json", spec), "host": HOST, "go_sha256": "a" * 64,
                   "sampling": {"benchtime": "100ms"}}
        measure = self.save("candidate-measurement.json", {"fixture": True})
        proposal = {"performance_comparisons": [{"replay": archive, "receipt": measure}]}
        timing = {"entry": long_rule["entry"], "conditions": self.conditions, "benchmark": long["benchmark"],
                  "baseline_ns_per_op": 100, "candidate_ns_per_op": 99.5, "significant": True}
        short_timing = dict(timing, benchmark=short["benchmark"], candidate_ns_per_op=100)
        with patch.object(verifier, "read_entry_receipt", return_value=({"same_entry": receipt}, None)), \
                patch.object(verifier, "checked_same_entry"), \
                patch.object(verifier, "performance_summary", return_value={"measurements": [timing, short_timing]}):
            rows, observed, _ = performance_gate.archived_comparisons(self.ws, proposal, policy)
            self.assertEqual([row["workload"] for row in rows], [long["id"]])
            self.assertEqual(observed, {self.baseline, self.optimized})
            short_rule["eligible_variants"].append(self.optimized)
            verdict = performance_gate.evaluate_policy(policy, rows, [])
            self.assertTrue(any(issue["workload"] == "short" and issue["code"] == "missing_comparison"
                                and issue["variant"] == self.optimized for issue in verdict["issues"]))

            short["input"] = self.fixture  # Both inputs are archived, but only one belongs to the short workload.
            receipt["spec"] = self.save("wrong-input.json", spec)
            with self.assertRaises(WorkspaceError):
                performance_gate.archived_comparisons(self.ws, proposal, policy)
            short["input"] = short_input
            short["modes"] = {key: dict(value, variant="unregistered", route="neon") for key, value in fallback.items()}
            receipt["spec"] = self.save("ineligible-fallback.json", spec)
            with self.assertRaises(WorkspaceError):
                performance_gate.archived_comparisons(self.ws, proposal, policy)
            long["modes"] = short["modes"] = fallback
            receipt["spec"] = self.save("fallback-only.json", spec)
            with self.assertRaises(WorkspaceError):
                performance_gate.archived_comparisons(self.ws, proposal, policy)

    def emit_default_artifacts(self, directory, binary, specification, go):
        spec = read_json(self.root / specification["path"])
        work = spec["workloads"][0]
        name = work["default"]["test"]
        marker = {"entry": spec["entry"], "workload": work["id"], "input_sha256": work["input"]["sha256"],
                  "unit": work["unit"], "work_per_op": work["work_per_op"], "calls": 1, "route": "go",
                  "variant": self.baseline, "switch_unset": True}
        events = [{"Action": "run", "Test": name},
                  {"Action": "output", "Test": name, "Output": "PLAN9_ENTRY " + json.dumps(marker)},
                  {"Action": "pass", "Test": name}, {"Action": "pass"}]
        (directory / "activate.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
        rounds = []
        sample = BENCHMARK + " 1 90 ns/op\n"
        for index in range(1, 11):
            filename = f"sample-{index}.txt"
            (directory / filename).write_text(sample, encoding="utf-8")
            rounds.append({"round": index, "mode": "default", "artifact": filename})
        (directory / "combined.txt").write_text(sample * len(rounds), encoding="utf-8")
        write_json(directory / "summary.json", {
            "schema_version": 1, "kind": "performance", "check_id": spec["check_id"],
            "intent": "default", "entry": spec["entry"], "result_tree": spec["result_tree"],
            "binary_sha256": ref(self.ws, binary)["sha256"],
            "measurements": [{"entry": spec["entry"], "benchmark": BENCHMARK, "conditions": self.conditions,
                              "candidate_samples": "combined.txt", "candidate_variant": self.baseline,
                              "untraced": True, "baseline": {"kind": "absolute", "reason": "fixture has no original ARM64"}}],
            "default_entry": {"binary": ref(self.ws, binary), "spec": specification,
                              "go_sha256": go["sha256"], "host": HOST, "switch_env": spec["switch_env"],
                              "switch_unset": True, "sampling": {"samples": 10, "benchtime": "100ms"},
                              "workloads": [{"id": work["id"], "activation": "activate.jsonl", "rounds": rounds}]},
        })

    def test_prepare_verify_publish_rechecks_small_unrealized_gain(self):
        workload = dict(self.scope_workload, baseline_kind="absolute", critical=False)
        del workload["default_baseline"]
        scope, policy = self.artifacts(workload=workload)
        routes = self.save("routes.json", {"schema_version": 1, "files": []})
        scan = self.save("scan.json", {"source_routes": routes})
        plan = {"schema_version": 2, "performance_scope": scope, "sve_execution_version": 1, "scan": scan}
        plan_ref = self.save("active-plan.json", plan)
        (self.repo / "entry.go").write_text("package fixture\n\nfunc Copy() {}\n", encoding="utf-8")
        self.ws.git("add", "entry.go")
        result_tree = self.ws.git("write-tree")
        change = self.root / "common.patch"
        change.write_bytes(self.ws.git_bytes("diff", "--full-index", self.tree, result_tree))
        saved_measurement = self.save("candidate-measurement.json", {"fixture": True})
        selection = self.save("selection.json", {
            "schema_version": 1, "base_commit": self.base, "candidates": [], "excluded": [{
                "candidate_id": "copy", "revision": 2, "status": "tested_not_selected",
                "reason": "Retained existing route", "evidence": saved_measurement}],
            "performance_comparisons": [{"replay": self.replay(), "receipt": saved_measurement}],
            "common": [{"id": "copy-api", "parent_tree": self.tree, "result_tree": result_tree,
                        "patch": ref(self.ws, change)}],
            "paths": ["entry.go"], "required_checks": [*self.builds, self.check], "performance_policy": policy,
        })
        measurement_spec = self.save("default-spec.json", {
            "schema_version": 1, "check_id": "default", "intent": "default", "entry": "Copy",
            "result_tree": result_tree, "switch_env": "FIXTURE_ONLY_MODE", "workloads": [{
                "id": "document", "input": self.fixture, "unit": "bytes", "work_per_op": 10,
                "conditions": self.conditions, "benchmark": BENCHMARK, "selector": "^BenchmarkCopy$/^public$",
                "default": {"variant": self.baseline, "route": "go", "test": "TestDefault"},
            }],
        })
        fake_go = self.root / "go-fixture"
        fake_go.write_bytes(b"locked Go identity")
        go = {**ref(self.ws, fake_go), "path": str(fake_go)}
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "asm").write_bytes(b"locked assembler identity")
        artifact_names = ["summary.json", "activate.jsonl", "combined.txt",
                          *(f"sample-{index}.txt" for index in range(1, 11))]
        spec = self.save("verification-spec.json", {
            "schema_version": 1, "go": go, "checks": {
                "amd64": {"args": ["./..."]}, "arm64": {"args": ["./..."]},
                "default": {"package": ".", "argv": [str(self.root / "driver-fixture"),
                                                     "@BINARY@", "@EVIDENCE_DIR@"],
                            "inputs": [measurement_spec, self.fixture], "summary": "summary.json",
                            "artifacts": artifact_names},
            },
        })
        resources = {"candidates": [], "function_dispositions": [], "completion": "complete"}

        def synthetic_command(argv, cwd, env, log, timeout):
            if argv[1] == "env":
                write_json(log, {"GOOS": "linux", "GOARCH": env["GOARCH"], "GOTOOLDIR": str(tools)})
            elif argv[1] == "test":
                Path(argv[argv.index("-o") + 1]).write_bytes(ARM64_FIXTURE)
                log.write_text("synthetic arm64 build\n", encoding="utf-8")
            elif argv[0].endswith("driver-fixture"):
                self.emit_default_artifacts(Path(argv[2]), Path(argv[1]), measurement_spec, go)
                log.write_text("synthetic timing fixture\n", encoding="utf-8")
            else:
                log.write_text("synthetic build fixture\n", encoding="utf-8")
            return 0

        comparisons, variants, _ = self.trusted_comparison()
        archived = (comparisons, variants, {"document": (HOST, go["sha256"], "100ms")})
        with patch.object(patch_gate, "active_plan", return_value=(plan_ref, plan)), \
                patch("plan9_sve_execution.validate_attempts", return_value={"status": "empty", "jobs": [], "errors": []}), \
                patch("plan9_regional.stage4_integration", return_value={"status": "ready", "jobs": [], "errors": []}), \
                patch.object(patch_gate.resources, "delivery_resources", return_value=resources), \
                patch.object(performance_gate, "archived_comparisons", return_value=archived), \
                patch.object(verifier.platform, "machine", return_value="aarch64"), \
                patch.object(verifier, "run_command", side_effect=synthetic_command):
            prepared = patch_gate.prepare(self.ws, SimpleNamespace(selection=selection["path"], output="build/final"))
            proposal = prepared["proposal"]["path"]
            result = verifier.verify(self.ws, proposal, spec["path"], "verification.json")
            self.assertEqual(result["status"], "pass", result)
            verdict = result["performance_selection"]
            self.assertEqual(verdict["status"], "partial")
            self.assertEqual(verdict["issues"][0]["code"], "mandatory_route_not_deployed")
            published = patch_gate.publish(self.ws, SimpleNamespace(proposal=proposal, verification="verification.json"))
            self.assertEqual(published["status"], "published")
            self.assertEqual(published["result_tree"], result_tree)
            self.assertIn(b"func Copy() {}", (self.root / published["patch"]["path"]).read_bytes())
            self.assertEqual(published["completion"], "partial")
            self.assertEqual(published["performance_selection"], verdict)
            self.assertEqual(published, patch_gate.report(self.ws))
            optimization = migration_report_patch.report_patch(self.ws, self.base, [])["optimization_geomean"]
            self.assertEqual(optimization["status"], "unavailable")
            self.assertEqual(optimization["representative_count"], 1)
            self.assertEqual(optimization["excluded"][0]["reason"], "no_comparable_baseline")
            patch_path = self.root / published["patch"]["path"]
            original_patch = patch_path.read_bytes()
            patch_path.write_bytes(original_patch + b"hand edit")
            with self.assertRaisesRegex(WorkspaceError, "artifacts differ"):
                patch_gate.report(self.ws)
            # Even editing the receipt to match the altered file cannot change the verified Git diff.
            record = self.root / published["publication"]["path"]
            original_record = record.read_bytes()
            rewritten = read_json(record)
            rewritten["patch"] = ref(self.ws, patch_path)
            record.write_text(json.dumps(rewritten), encoding="utf-8")
            with self.assertRaisesRegex(WorkspaceError, "verified project tree"):
                patch_gate.report(self.ws)
            record.write_bytes(original_record)
            patch_path.write_bytes(original_patch)

            prior = deepcopy(result)
            prior["performance_selection"] = {"status": "pass", "issues": [], "workloads": [{
                **verdict["workloads"][0], "status": "pass", "required_routes": [], "issues": []}]}
            old_verification = self.save("prior-policy-verification.json", prior)
            with self.assertRaisesRegex(WorkspaceError, "Performance selection did not pass revalidation"):
                patch_gate.publish(self.ws, SimpleNamespace(proposal=proposal, verification=old_verification["path"]))


if __name__ == "__main__":
    unittest.main()
