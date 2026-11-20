"""Keep a repaired resource's own exact inspection while the original queue is still active."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0,str(SCRIPTS))
from plan9_generation_inventory import frozen_observation
from plan9_generation_queue import current_view
from plan9_sve_execution import MissingAttempt
from plan9_workspace import Workspace, ref, write_json


class Revisions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        subprocess.run(["git","init","-q",self.root/"project"],check=True)
        self.ws=Workspace(self.root,"project")
        self.active=self.file("task.json",{"id":"scheduled"})
        self.ctx={"task_plan":self.active,"task_id":"job","parent_tree":"source","features":["sve"],
                  "toolchain":{"go":"fixed"},"catalog":{"signed":"value"},"runtime_context":{"session":"parent"}}
        self.old={**self.ctx,"functions":[{"id":"f","semantics":{"orig":"a"}}]}
        self.oldref=self.file("old-inspect.json",self.old)
        self.new={**self.ctx,"functions":[{"id":"f","semantics":{"repair":"b"}}]}
        self.newref=self.file("repair-inspect.json",self.new)
        self.frozen={**self.ctx,"candidate_id":"c","inspection":self.newref,"revision":2,
                     "regional_sve":{"function_id":"f","region_id":"whole","entry":"Write"}}
        self.v1=self.file("resource-plans/c/1.json",{**self.frozen,"inspection":self.oldref,"revision":1})
        self.v2=self.file("resource-plans/c/2.json",self.frozen)
        self.anchors={(self.newref["path"],self.newref["sha256"]):self.new}
        self.slot={"candidate_id":"c","task_id":"job","function_id":"f","region_id":"whole","entry":"Write",
                   "isa":"sve","scope":"complete_loop","status":"generation_failed","resource_plan":self.v1,
                   "result":{"candidate_id":"c","status":"generation_failed","resource_plan":self.v1}}
        self.state={"phase":"running","active":self.active,"log":"worker.log","manifest":self.active,"slots":[self.slot]}

    def file(self,name,body):
        path=self.ws.path(name);path.parent.mkdir(parents=True,exist_ok=True);write_json(path,body)
        return ref(self.ws,path)

    def test_side_installed_verifier_checks_actual_generated_assets(self):
        import shutil
        import plan9_resources as resources

        verifier = self.root / "verifier"
        original = self.root / "generator"
        for install in (verifier, original):
            (install / "scripts").mkdir(parents=True)
            (install / "kernel.tmpl").write_text("verified source")
        (original / "scripts" / "plan9_sve_execution.py").write_text("")
        (original / "scripts" / "plan9_resources.py").write_text(
            "from hashlib import sha256\nfrom pathlib import Path\n"
            "def catalog_identity():\n"
            "    path = Path(__file__).parents[1] / 'kernel.tmpl'\n"
            "    return {'kernel.tmpl': sha256(path.read_bytes()).hexdigest()}\n")
        (verifier / "scripts" / "plan9_sve_execution.py").symlink_to(original / "scripts" / "plan9_sve_execution.py")
        current = verifier / "scripts" / "plan9_resources.py"
        shutil.copyfile(resources.__file__, current)
        with patch.object(resources, "__file__", str(current)), patch.object(resources, "SKILL", verifier):
            expected = resources.sha256_file(original / "kernel.tmpl")
            self.assertEqual(resources.catalog_identity(), {"kernel.tmpl": expected})
            (verifier / "kernel.tmpl").write_text("different local emitter source")
            with self.assertRaisesRegex(ValueError, "changed a frozen catalog"):
                resources.catalog_identity()
            (original / "kernel.tmpl").write_text("different local emitter source")
            self.assertNotEqual(resources.catalog_identity()["kernel.tmpl"], expected)

    def test_exact_digest_and_unchanged_target_allow_distinct_semantics(self):
        with patch("plan9_sve_execution.specialist_region",return_value={"region_id":"whole"}):
            binding=frozen_observation(self.frozen,self.anchors,self.old)
            self.assertEqual(binding[1]["semantics"],{"repair":"b"})
            for updated,target in [
                ({**self.frozen,"inspection":{**self.newref,"sha256":"changed"}},self.old),
                (self.frozen,{**self.old,"catalog":{"signed":"new"}}),
                (self.frozen,{**self.old,"features":[]}),
                (self.frozen,{**self.old,"runtime_context":{"session":"other"}})]:
                self.assertIsNone(frozen_observation(updated,self.anchors,target))

    def test_live_view_prefers_verified_repair_and_preserves_raw_queue(self):
        job={"candidate_id":"c","status":"generated","resource_plan":self.v2}
        with (patch("plan9_resources.catalog_identity",return_value=self.ctx["catalog"]),
              patch("plan9_sve_execution.registered_inspections",return_value=[(self.newref,self.new)]),
              patch("plan9_sve_execution.specialist_region",return_value={"region_id":"whole"}),
              patch("plan9_sve_execution.execute_plan",return_value=job) as observed):
            state=current_view(self.ws,self.state)
            self.assertEqual(state["jobs"],[job])
            self.assertEqual(state["queue"]["counts"],{"generation_failed":1})
            self.assertEqual(state["queue"]["current_revisions"][0]["current"],self.v2)
            self.assertFalse(observed.call_args.kwargs["execute"])
            observed.side_effect=MissingAttempt("new revision in progress")
            pending=current_view(self.ws,self.state)
            self.assertEqual(pending["jobs"],[])
            self.assertEqual(pending["reviews"][0]["next_action"],"resume_scheduled_generation")
            self.assertEqual(self.state["slots"][0]["result"]["status"],"generation_failed")
