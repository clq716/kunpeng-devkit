"""Run the Stage 4 controller against a local OpenCode event-stream fixture."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_complete_loop import SCRIPTS
import plan9_stage4_resume as driver
from plan9_runtime import RUNTIME_FILE, capabilities
from plan9_workspace import WorkspaceError, read_json, write_json


class Continuation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "candidate"
        self.cwd = self.root / "original"
        self.cwd.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.model = {"providerID": "example", "id": "chosen", "variant": "fast"}
        self.parent = {"session": "ses_parent", "model": self.model}
        words = [1 << 22, 0]
        self.target = {"hwcap": words, "sve_vl_bytes": 32, **capabilities(words, 32)}
        path = self.root / RUNTIME_FILE
        path.parent.mkdir()
        write_json(path, {"schema_version": 1, "target": self.target, "parent": self.parent})
        self.meta = self.root / "export.json"
        self.meta.write_text(json.dumps({"info": {"id": "ses_parent", "model": self.model,
                             "location": {"directory": str(self.cwd)}, "time": {"busy": 1, "idle": 2}},
                             "messages": [{"id":"msg_first","type":"assistant","time":{"completed":2},
                                           "finish":"stop","model":self.model},{"type":"idle"}]}))
        self.binary = self.root / "opencode"
        self.binary.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["TRIAL_DIR"])
meta = root / "export.json"
if sys.argv[2:4] == ["session","export"]:
    print(meta.read_text())
else:
    assert sys.argv[1:8] == ["--standalone","run","--session","ses_parent","--model","example/chosen#fast","--format"]
    assert "--auto" not in sys.argv and os.getenv("PLAN9_RESUME_CHILD")
    data = json.loads(meta.read_text())
    assert os.getcwd() == data["info"]["location"]["directory"]
    n = len(list(root.glob("invoked-*"))) + 1
    mid = "msg_" + str(n)
    (root / ("invoked-" + str(n))).write_text(str(sys.argv))
    print(json.dumps({"type":"step_start","sessionID":"ses_parent","part":{"messageID":mid}}))
    limited = (root/"limit").exists()
    msg = {"type":"assistant","id":mid,"model":data["info"]["model"],"time":{"completed":n+2},"finish":"stop"}
    if limited:
        err = {"type":"provider.free-limit","status":429}
        print(json.dumps({"type":"error","error":err}))
        msg.update(finish="error",error=err)
    data["messages"] += [msg,{"type":"idle"}]
    meta.write_text(json.dumps(data))
    sys.exit(1 if limited else 0)
""")
        self.binary.chmod(0o700)
        log = self.root / "events.jsonl"
        log.write_text(json.dumps({"sessionID":"ses_parent","part":{"messageID":"msg_first"}}) + "\n")
        exit_file = self.root / "exit"
        exit_file.write_text("0\n")
        self.args = SimpleNamespace(work_dir=self.root, repo=self.repo, session_dir=self.cwd, after_log=log,
                                    exit_file=exit_file, max_turns=3, auto=False, retry=False)
        env = patch.dict(os.environ, {"PLAN9_SVE_OPENCODE":str(self.binary), "TRIAL_DIR":str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.state = {"status":"pending","active_plan":{"sha256":"p"},"reviews":[{"region_id":"r","status":"awaiting_entry_trial"}]}
        for mock in (patch.object(driver, "measured_target", return_value=self.target),
                     patch.object(driver, "snapshot", side_effect=lambda ws, rt: dict(self.state))):
            mock.start()
            self.addCleanup(mock.stop)

    def test_wait_unchanged_dedup_then_repair(self):
        result = driver.resume(self.args)
        self.assertEqual(result["reason"], "unchanged_formal_evidence")
        self.assertEqual(driver.resume(self.args)["reason"], "unchanged_formal_evidence")
        self.assertEqual(len(list(self.root.glob("invoked-*"))), 1)
        self.args.retry = True
        driver.resume(self.args)
        self.assertEqual(len(list(self.root.glob("invoked-*"))), 2)
        self.state = {"status":"complete","completion":{"sha256":"official"}}
        self.assertEqual(driver.resume(self.args)["completion"]["sha256"], "official")

    def test_recovered_driver_plan_is_bound_to_its_actual_parent(self):
        from plan9_workspace import Workspace, ref
        ws = Workspace(self.root, self.repo)
        handoff = self.root / "handoff.json"
        write_json(handoff, {"scope":"fixture"})
        self.args.prepared_plan = self.root / "proposal.json"
        write_json(self.args.prepared_plan, {"handoff":ref(ws, handoff), "tasks":[{"id":"records"}],
                                            "parent_plan":self.state["active_plan"]})
        driver.resume(self.args)
        state = read_json(next(self.root.glob("reports/stage4-resume/*/turn-000001/state.json")))
        self.assertEqual(state["prepared_plan"], ref(ws, self.args.prepared_plan))
        self.assertIn(str(self.args.prepared_plan), (self.root / "invoked-1").read_text())

    def test_busy_wrong_identity_and_child_rejected_before_continuation(self):
        old = read_json(self.meta)
        old["info"]["time"]["busy"] = 9
        self.meta.write_text(json.dumps(old))
        with self.assertRaisesRegex(WorkspaceError, "idle"):
            driver.resume(self.args)
        old["info"]["time"]["idle"] = 10
        old["messages"][0]["model"] = {"providerID":"other", "id":"free"}
        self.meta.write_text(json.dumps(old))
        with self.assertRaisesRegex(WorkspaceError, "sealed parent model"):
            driver.resume(self.args)
        with patch.dict(os.environ, {"PLAN9_SVE_MODEL_CHILD":"1"}), self.assertRaisesRegex(WorkspaceError, "worker"):
            driver.resume(self.args)
        self.assertFalse(list(self.root.glob("invoked-*")))

    def test_quota_stops_the_batch_and_recovery_requires_explicit_retry(self):
        limited = self.root / "limit"
        limited.touch()
        with self.assertRaisesRegex(WorkspaceError, "429"):
            driver.resume(self.args)
        limited.unlink()
        with self.assertRaisesRegex(WorkspaceError, "429"):
            driver.resume(self.args)
        self.assertEqual(len(list(self.root.glob("invoked-*"))), 1)
        self.args.retry = True
        self.assertEqual(driver.resume(self.args)["reason"], "unchanged_formal_evidence")
        self.assertEqual(len(list(self.root.glob("invoked-*"))), 2)

    def test_failed_parent_exit_is_retryable_only_after_idle_session_attestation(self):
        self.args.exit_file.write_text("1\n")
        with self.assertRaisesRegex(WorkspaceError, "exit 1"):
            driver.resume(self.args)
        self.args.retry = True
        self.args.after_log.write_text(json.dumps({"sessionID": "ses_parent",
                                                   "part": {"messageID": "different"}}))
        self.args.exit_file.touch()
        with self.assertRaisesRegex(WorkspaceError, "current completed turn"):
            driver.resume(self.args)
        self.args.after_log.write_text(json.dumps({"sessionID": "ses_parent",
                                                   "part": {"messageID": "msg_first"}}))
        self.args.exit_file.touch()
        self.assertEqual(driver.resume(self.args)["reason"], "unchanged_formal_evidence")


if __name__ == "__main__":
    unittest.main()
