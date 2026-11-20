"""Keep queued work accountable across service errors, process crashes and active-plan changes."""
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import unittest
from unittest.mock import patch

from generation_trials import SCRIPTS
import plan9_generation_queue as queue
from plan9_runtime import model_gate_dir
from plan9_workspace import Workspace, read_json, ref, verify_ref, write_json


class BackgroundGeneration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(root / "repo")], check=True)
        self.ws = Workspace(root, "repo")
        self.plan = {"runtime_context": {"path": "runtime", "sha256": "a" * 64}}
        path = self.ws.path("plan.json")
        write_json(path, self.plan)
        self.active = ref(self.ws, path)
        pointer = self.ws.path(queue.ACTIVE_PLAN_PATH)
        pointer.parent.mkdir()
        write_json(pointer, {"plan": self.active})
        self.directory = queue.root_directory(self.ws, self.active) / "queue"
        self.directory.mkdir(parents=True)
        self.statepath = self.directory / "state.json"
        self.state = {"active":self.active, "phase":"preparing", "log":"worker.log"}
        write_json(self.directory / "latest.json", {"state":self.ws.relative(self.statepath)})
        self.rows = [{"scope":"complete_loop" if i%2 else "region", "function_id":"f", "region_id":str(i), "entry":"Write",
                      "isa":"sve", "task_id":"one", "candidate_id":str(i), "model": i>0, "satisfied_regions":[],
                      "status":"scheduled", "resource_plan":{"path":f"jobs/{i}.json","sha256":str(i)*64}} for i in range(8)]
        self.prepared = {"jobs":self.rows,"reviews":[],"errors":[],"inspections":[]}

    def runner(self, submit, workers=3):
        with patch.object(queue, "process", return_value=self.prepared) as prepare, \
                patch.object(queue, "execute_scheduled", side_effect=submit):
            queue.run(self.ws, self.active, self.statepath, self.state, workers=workers, retry=False)
            self.assertTrue(prepare.call_args.kwargs["prepare_only"])

    def test_full_order_is_frozen_before_three_jobs_run_and_parent_sees_first_ready(self):
        limit_reached, release, first_returned = Event(), Event(), Event()
        seen,lock = [],Lock()
        def submit(ws, active, plan, row, **kwargs):
            manifest = read_json(verify_ref(ws,self.state["manifest"]))
            self.assertEqual([r["candidate_id"] for r in manifest["jobs"]],[str(i) for i in range(8)])
            with lock:
                seen.append(row["candidate_id"])
                if len(seen)==3: limit_reached.set()
                if len(seen)==4: first_returned.set()
            if row["candidate_id"]=="0": self.assertTrue(limit_reached.wait(10))
            else: self.assertTrue(release.wait(10))
            return {"status":"generated", "candidate_id":row["candidate_id"]}
        handle=Thread(target=self.runner,args=(submit,))
        handle.start()
        try:
            self.assertTrue(first_returned.wait(10))
            s=queue.summarize(read_json(self.statepath))
            self.assertEqual(s["queue"]["total"],8)
            self.assertEqual(s["status"],"generation_pending")
            self.assertEqual(s["jobs"][0]["candidate_id"],"0")
            self.assertEqual(len(seen),4)
        finally:
            release.set()
            handle.join(10)
        self.assertFalse(handle.is_alive())
        self.assertEqual(self.state["phase"],"drained")
        self.assertEqual(len(seen),len(set(seen)))

    def test_service_block_defers_model_work_and_keeps_all_rows_in_manifest(self):
        gate=model_gate_dir(self.ws.root,self.plan["runtime_context"]);gate.mkdir(parents=True)
        write_json(gate/"blocked.json",{"error":"429"})
        self.runner(lambda *args,**kwargs:{"status":"generated"})
        state=queue.summarize(self.state)
        self.assertEqual(state["queue"]["counts"],{"generated":1,"waiting_for_model_service":7})
        self.assertEqual(state["status"],"generation_pending")
        self.assertEqual(len(state["reviews"]),7)

    def test_superseded_work_cannot_report_generation_complete(self):
        superseded={"sha256":"f"*64, "path":"new-plan.json"}
        def change(*args,**kwargs):
            queue.publish(self.ws.path(queue.ACTIVE_PLAN_PATH),{"plan":superseded})
            return {"status":"generated"}
        self.runner(change,workers=1)
        snapshot=queue.summarize(self.state)
        self.assertEqual(snapshot["queue"]["state"],"superseded")
        self.assertEqual(snapshot["queue"]["counts"],{"generated":1,"scheduled":7})
        self.assertEqual(snapshot["status"],"generation_pending")

    def test_crashed_worker_leaves_a_readable_pending_inventory(self):
        self.state.update(phase="running", slots=self.rows, manifest=ref(self.ws,self.ws.path("plan.json")))
        queue.publish(self.statepath,self.state)
        before=read_json(self.statepath)
        state=queue.incomplete_queue(self.ws,self.active)
        self.assertEqual(state["queue"]["state"],"interrupted")
        self.assertEqual(state["queue"]["counts"],{"scheduled":8})
        self.assertEqual(before,read_json(self.statepath))

    def test_generation_error_retains_actual_error_log_and_remaining_jobs(self):
        def action(ws,active,plan,row,**kwargs):
            if row["candidate_id"]=="1": raise ValueError("assembler rejected candidate")
            return {"status":"generated"}
        self.runner(action)
        snap=queue.summarize(self.state)
        error,=snap["errors"]
        self.assertIn("assembler rejected",verify_ref(self.ws,error["log"]).read_text())
        self.assertEqual(snap["queue"]["counts"],{"generated":7,"generation_error":1})
        self.assertEqual(snap["status"],"generation_pending")
