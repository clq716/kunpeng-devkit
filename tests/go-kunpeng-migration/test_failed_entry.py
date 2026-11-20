"""Retain an actual failed native-entry trial without promoting it or losing its generation."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from generation_trials import SCRIPTS
from plan9_failed_entry import checked_failure
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


class FailedEntry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        subprocess.run(["git", "init", "-q", root/"repo"],check=True)
        self.ws=Workspace(root,root/"repo")
        self.parent=self.ws.git("write-tree")
        asm="TEXT ·step(SB), NOSPLIT, $0-0\n\tRET\n"
        file=self.ws.repo/"step_arm64.s";file.write_text(asm)
        self.ws.git("add",file.name)
        self.tree=self.ws.git("write-tree")
        kernel=root/"generated.s";kernel.write_text(asm)
        plan={"parent_tree": self.parent,"first_entry":{"implementation":{"file":file.name,"symbol":"·step"}}}
        planfile=root/"plan";write_json(planfile,plan)
        planref=ref(self.ws,planfile)
        self.plan=plan;self.planref=planref
        self.attempt={"resource_plan":planref,"status":"generated","outputs":[ref(self.ws,kernel)]}
        self.dir=root/"run"; self.dir.mkdir();self.log=self.dir/"activation-debug.jsonl"
        self.log.write_text('{"Action":"fail"}\n');delta=self.dir/"tested.patch"
        delta.write_bytes(self.ws.git_bytes("diff","--binary","--full-index","--no-renames","--no-ext-diff","--no-textconv",self.parent,self.tree,"--"))
        self.failed={"status":"failed","resource_plan":planref,"parent_tree":self.parent,"result_tree":self.tree,
                "error":f"First-entry activation-debug failed (1), see {self.log}"}
        self.spec={"resource_plan":planref,"generation_attempt":{"path":"generated-record","sha256":"0"*64}}
    def check(self):
        self.failed["files"]={n:ref(self.ws,self.dir/n) for n in ("tested.patch",self.log.name)}
        path=self.dir/"failure.json";path.write_text(json.dumps(self.failed))
        self.spec["first_entry_failure"]=ref(self.ws,path)
        with patch("plan9_resources.load_plan",return_value=self.plan),patch("plan9_sve_execution.read_attempt",return_value=self.attempt):
            return checked_failure(self.ws,self.spec)
    def test_rejection_preserves_its_real_generated_tree(self):
        self.assertEqual(self.check()["failed_tree"],self.tree)
        self.assertNotIn("first_entry_receipt",self.check())
    def test_different_plan_patch_or_success_log_cannot_stand_in_for_failure(self):
        self.attempt["resource_plan"]={**self.planref,"sha256":"1"*64}
        with self.assertRaisesRegex(WorkspaceError,"actually generated"):self.check()
        self.attempt["resource_plan"]=self.planref
        self.log.write_text('{"Action":"pass"}\n')
        with self.assertRaisesRegex(WorkspaceError,"report failure"):self.check()
        self.log.write_text('{"Action":"fail"}\n')
        (self.dir/"tested.patch").write_bytes(b"unrelated patch")
        with self.assertRaisesRegex(WorkspaceError,"tested first-entry patch"):self.check()

    def test_named_test_failure_is_backed_by_the_runner_differential_log(self):
        self.log = self.dir / "differential.jsonl"
        self.log.write_text('{"Action":"fail"}\n')
        self.failed["error"] = f"First-entry test failed (1), see {self.log}"
        self.assertEqual(self.check()["failed_tree"], self.tree)
        self.failed["error"] = f"First-entry asmdecl failed (1), see {self.log}"
        with self.assertRaisesRegex(WorkspaceError, "diagnostic disagree"):
            self.check()

    def test_passing_process_can_reproduce_a_missing_native_call(self):
        self.plan['first_entry'].update(test='TestEntry', symbol='Write')
        self.log = self.dir / 'differential.jsonl'
        events = [{'Action': 'run', 'Test': 'TestEntry'}, {'Action': 'pass', 'Test': 'TestEntry'}, {'Action': 'pass'}]
        self.log.write_text(''.join(json.dumps(e)+'\n' for e in events))
        self.failed['error'] = 'Require an executed passing named differential and its observed candidate calls'
        self.assertEqual(self.check()['failed_tree'], self.tree)
        self.plan['first_entry']['test'] = 'TestOther'
        with self.assertRaisesRegex(WorkspaceError, 'actually run'):
            self.check()
        self.plan['first_entry']['test'] = 'TestEntry'
        self.failed['error'] = 'different error'
        with self.assertRaisesRegex(WorkspaceError, 'different rejection'):
            self.check()
        self.failed['error'] = 'Require an executed passing named differential and its observed candidate calls'
        observation = dict(entry='Write', implementation='·step', candidate_calls=1, checked_cases=1)
        events.insert(1, dict(Action='output', Test='TestEntry', Output='PLAN9_FIRST_ENTRY '+json.dumps(observation)))
        for e in events:
            e['Package'] = 'example.org/test'
        self.log.write_text(''.join(json.dumps(e)+'\n' for e in events))
        with self.assertRaisesRegex(WorkspaceError, 'does not reproduce'):
            self.check()
