"""A qualifying instrumented experiment still needs an ordinary public dispatch before close."""
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0,str(SCRIPTS))
from plan9_public_dispatch import find_dispatch, receipt_catalog
from plan9_regional import stage4_integration
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


class PublicEvidence(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        subprocess.run(["git","init","-q",root/"project"],check=True)
        self.ws=Workspace(root,"project")
        self.tree=self.ws.index_tree(self.ws.repo)
        self.entry={"file":"api.go","symbol":"Writer.Write"}
        self.active=self.save("asm_graph/tasks.json", {"id":"task"})
        self.saved={"task_plan":self.active,"candidate_id":"outer","revision":1,
                    "regional_sve":{"entry":"Writer.Write","function_id":"owner"},
                    "first_entry":{**self.entry,"test":"TestWrite"}}
        self.resource=self.save("asm_graph/resource-plans/outer/1.json",self.saved)
        self.first=self.save("reports/first.json",{"status":"passed"})
        self.comparison=self.save("reports/compare.json",{"spec":self.save("reports/shared.json",{"entry":"Writer.Write"})})
        self.source={"resource_plan":self.resource,"result_tree":self.tree,"function_id":"owner","entry":self.entry}
        self.spec=self.save("custom-client/public-spec.json",self.source)
        self.report=self.save("custom-client/production.json",{"spec":self.spec})
        self.archive={"candidate_id":"outer","revision":1,"result_tree":self.tree,"resources":{
            "plan":self.resource,"use":self.save("reports/use.json",{"entries":[]}),"first_entry_receipt":self.first}}
        self.replay=self.save("reports/plan9-candidates/outer/1/replay.json",self.archive)

    def save(self,n,value):
        path=self.ws.path(n);path.parent.mkdir(parents=True,exist_ok=True);write_json(path,value);return ref(self.ws,path)

    def test_receipts_from_custom_output_are_verified_for_the_exact_tree_and_entry(self):
        index=receipt_catalog(self.ws)
        with patch("plan9_public_dispatch.checked") as check:
            self.assertEqual(find_dispatch(self.ws,index,self.resource,self.tree,"owner",self.entry),self.report)
            check.assert_called_once()
            for resource,tree,entry in ((self.resource,"different-tree",self.entry),
                                        (self.resource,self.tree,{**self.entry,"symbol":"Other"}),
                                        ({**self.resource,"sha256":"other"},self.tree,self.entry)):
                with self.assertRaisesRegex(WorkspaceError,"public_dispatch"):
                    find_dispatch(self.ws,index,resource,tree,"owner",entry)
        with patch("plan9_public_dispatch.checked",side_effect=WorkspaceError("invalid native evidence")):
            with self.assertRaisesRegex(WorkspaceError,"invalid native evidence"):
                find_dispatch(self.ws,index,self.resource,self.tree,"owner",self.entry)

    def test_missing_public_route_stays_actionable_without_repeating_the_valid_trial(self):
        for absent in (True,False):
            row={"scope":"complete_loop","region_id":"loop","function_id":"owner","status":"pending",
                 "business_entry":{"entry":"Writer.Write",**self.entry},"resource_plan":self.resource}
            plan={"base_commit":"base","runtime_context":{"measured":True},"tasks":[]}
            execution={"jobs":[],"errors":[],"reviews":[]}
            with ExitStack() as stack:
                for target,result in [
                    ("plan9_tasks.plan_lineage",[self.active]),("plan9_regional.handoff_rows",[row]),
                    ("plan9_regional.inspected_contexts",{}),("plan9_regional.matches_trial",True),
                    ("plan9_patch_gate.candidate_patch",(None,self.archive)),("plan9_resources.verify_archive",self.saved),
                    ("plan9_regional.integration_for",{"target":self.entry,"differential_tests":["TestWrite"]})]:
                    stack.enter_context(patch(target,return_value=result))
                compared=stack.enter_context(patch("plan9_regional.loop_comparison",return_value=self.comparison))
                stack.enter_context(patch("plan9_public_dispatch.checked",side_effect=WorkspaceError("test-only") if absent else None))
                outcome=stage4_integration(self.ws,self.active,plan,execution,run_comparisons=True)
            result,=outcome["jobs"]
            self.assertEqual(result["comparison"],self.comparison)
            self.assertEqual(compared.call_args.kwargs["execute"],not absent)
            if absent:
                self.assertEqual(result["status"],"pending")
                self.assertEqual(result["next_action"],"prove_public_dispatch")
                self.assertEqual(result["first_entry_receipt"],self.first)
            else:
                self.assertEqual(outcome["status"],"ready")
                self.assertEqual(result["production_dispatch"],self.report)

    def test_scalar_lifecycle_review_requires_its_own_checked_ordinary_dispatch(self):
        from plan9_workspace import read_json
        review = {"task_id":"startup", "function_id":"owner", "entry":"Writer.Write",
                  "next_action":"plan_initialization_and_public_cache_consumption","producer":{"cache":"Configured"}}
        for valid, same in ((True,True),(True,False),(False,True)):
            row = {"task_id":"startup", "scope":"business_function", "function_id":"owner",
                   "business_entry":{"entry":"Writer.Write",**self.entry}, "status":"pending"}
            plan={"base_commit":"base","tasks":[],"runtime_context":self.active,"business_entry_review":[review]}
            saved={**self.saved,"initialization":review if same else {**review, "producer":{"cache":"Different"}}}
            def load(path):
                return saved if path == self.ws.path(self.resource["path"]) else read_json(path)
            with ExitStack() as context:
                for mod, result in [
                    ("plan9_tasks.plan_lineage",[self.active]),("plan9_regional.handoff_rows",[row]),
                    ("plan9_regional.inspected_contexts",{}),("plan9_regional.matches_trial",True),
                    ("plan9_patch_gate.candidate_patch",(None,self.archive)),("plan9_resources.verify_archive",saved),
                    ("plan9_regional.integration_for",{"target":self.entry,"differential_tests":["TestWrite"]})]:
                    context.enter_context(patch(mod,return_value=result))
                context.enter_context(patch("plan9_regional.read_json",side_effect=load))
                context.enter_context(patch("plan9_public_dispatch.checked", side_effect=None if valid else WorkspaceError("missing native events")))
                result=stage4_integration(self.ws,self.active,plan,{"jobs":[],"reviews":[],"errors":[]})
            self.assertEqual(result["status"],"ready" if valid and same else "pending")
            self.assertEqual(bool(result["reviews"]),not (valid and same))
