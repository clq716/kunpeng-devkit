"""Only a genuinely successful worker followed by a failed generator can donate its response."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_complete_loop import SCRIPTS
from plan9_sve_execution import archived_model, digest, earlier_generation, recorded_generation, replay_request_lineage
from plan9_workspace import WorkspaceError


class ModelSourceReplay(unittest.TestCase):
    def test_unintegrated_generation_is_visible_only_for_the_same_frozen_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            groups = Path(tmp) / "jobs"
            current = {"resource_plan": {"sha256": "plan"}, "runtime_context": "measured", "runner": "a" * 64}
            old = {**current, "runner": "b" * 64}
            attempt = groups / digest(old) / "attempt-one"
            attempt.mkdir(parents=True)
            (attempt / "job.json").write_text(json.dumps({"identity": old}))
            path = attempt / "receipt.json"
            path.write_text("{}")
            ws, row = SimpleNamespace(), {**old, "status": "generation_failed"}
            with patch("plan9_sve_execution.ref", return_value={"path": str(path)}), patch(
                    "plan9_sve_execution.read_attempt", return_value=row) as verified:
                self.assertEqual(earlier_generation(ws, groups, current)[1]["status"], "generation_failed")
                verified.assert_called_once_with(ws, {"path": str(path)})
                self.assertIsNone(earlier_generation(ws, groups, {**current, "resource_plan": {"sha256": "other"}}))
                row["runtime_context"] = "unverified"
                with self.assertRaisesRegex(WorkspaceError, "differs"):
                    earlier_generation(ws, groups, current)

    def test_only_an_exact_archived_manifest_survives_runner_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = SimpleNamespace(path=lambda path: root / path)
            identity = dict(candidate_id="candidate", revision=1, parent_tree="tree",
                            resource_plan={"sha256": "plan"}, runtime_context="runtime", runner="updated")
            receipt = {"path": "attempt.json"}
            source = {**identity, "runner": "original", "status": "generated", "manifest": {"path": "manifest.json"}}
            copy = {"path": "copy.json"}
            for name in ("manifest.json", "copy.json"):
                (root / name).write_text("{}")
            archive = dict(candidate_id="candidate", revision=1, status="recorded", parent_tree="tree",
                           resources={"generation_attempt": receipt, "plan": identity["resource_plan"]},
                           generator={"manifest": copy})
            path = ws.path("reports/plan9-candidates/candidate/1/replay.json")
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(archive))
            with patch("plan9_sve_execution.read_attempt", return_value=source), patch(
                    "plan9_sve_execution.verify_ref", side_effect=lambda _, r: root / r["path"]):
                self.assertEqual(recorded_generation(ws, identity),(receipt, source))
                self.assertIsNone(recorded_generation(ws, {**identity, "runtime_context": "other"}))
                (root / "copy.json").write_text("changed")
                with self.assertRaisesRegex(WorkspaceError, "manifest"):
                    recorded_generation(ws, identity)

    def test_corrected_source_retains_its_prior_failure(self):
        source = {"path": "generated/receipt.json", "sha256": "original"}
        failure = {"path": "failed/receipt.json", "sha256": "failed"}
        job = {"region_id": "outer", "function_id": "scan", "runtime_context": "measured"}
        ws = SimpleNamespace(env={"PLAN9_REUSE_MODEL_ATTEMPT": source["path"]}, path=Path)
        donor = {**job, "previous_attempt": failure}
        with patch("plan9_sve_execution.ref", return_value=source), patch(
                "plan9_sve_execution.read_attempt", return_value=donor) as read:
            self.assertEqual(replay_request_lineage(ws, job), (source, failure))
            read.assert_called_once_with(ws, source)
            with self.assertRaisesRegex(WorkspaceError, "differs"):
                replay_request_lineage(ws, {**job, "previous_attempt": {"path": "different"}})
            donor["model_replay"] = source
            with self.assertRaisesRegex(WorkspaceError, "original source-producing"):
                replay_request_lineage(ws, job)

    def test_failed_generator_only_donates_same_semantic_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def save(name, content):
                (root/name).write_text(content)
                return {"path":name}
            def request(revision, span):
                spec = {"candidate_id":"g", "revision":revision, "generation":{"function":"scan"}}
                plan = save(f"plan{revision}.json",json.dumps(spec))
                context = {"symbol":"scan","revision":revision,"resource_plan":plan,"candidate_id":"g","span":span}
                return {"model_request":save(f"ask{revision}.txt", "source only\n"+json.dumps(context)), "resource_plan":plan}
            def resolve(_, reference):
                return root/reference["path"]
            bound = dict.fromkeys(("runtime_context","parent_tree","source","toolchain","function_id","region_digest",
                                   "scope","isa","business_entries","word_constraint","word_scope"), "fixed")
            model = {"name":"model","exit_code":0}
            fail = {"name":"generate","exit_code":1}
            old = dict(bound, **request(1,[3,4]), status="generation_failed",model_execution={"id":"worker"},
                       commands=[model,fail])
            source = save("receipt.json",json.dumps(old))
            record = {**bound, **request(2,[3,4])}
            with patch("plan9_sve_execution.verify_ref", side_effect=resolve), patch("plan9_sve_execution.read_attempt",return_value=old):
                self.assertIs(archived_model(None,source,record),old)
                for steps in ([{**model,"exit_code":1},fail],[model],[model,{**fail,"exit_code":0}]):
                    old["commands"] = steps
                    with self.assertRaises(WorkspaceError):
                        archived_model(None,source,record)
                old["commands"] = [model,fail]
                with self.assertRaisesRegex(WorkspaceError,"different instructions"):
                    archived_model(None,source,{**bound,**request(3,[3,5])})


if __name__ == "__main__":
    unittest.main()
