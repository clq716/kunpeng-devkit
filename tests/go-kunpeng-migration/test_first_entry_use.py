"""Reconcile an unchanged Go method with its native first-entry evidence and immutable actual-use input."""

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))

from plan9_entry_use import bind_use
from plan9_regional import integration_for
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


class FirstEntryUse(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo = root/'repo'
        for name in ('back', 'public'):
            (repo/name).mkdir(parents=True, exist_ok=True)
        (repo/'go.mod').write_text('module example.org/fixture\n\ngo 1.16\n')
        self.method = 'func (s *State) Apply() int {\n    return candidate()\n}'
        (repo/'back/app.go').write_text('package back\ntype State struct{}\n' + self.method + '\n')
        (repo/'back/kernel.go').write_text('package back\nfunc candidate() int {return 1}\n')
        (repo/'public/api.go').write_text('package public\nimport "example.org/fixture/back"\ntype Handle = back.State\n')
        subprocess.run(['git','init','-q',repo],check=True)
        ws = self.ws = Workspace(root, repo)
        ws.git('add','.')
        ws.git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','base')
        (repo/'back/kernel.go').write_text('package back\nfunc candidate() int {return 2}\n')
        ws.git('add','.')
        self.tree = ws.index_tree(ws.repo)
        public = {'entry':'public.Handle.Apply', 'source_file':'public/api.go','file':'back/app.go',
                  'symbol':'State.Apply','functions':['f']}
        self.task = self.save('tasks.json',{'tasks':[{'id':'task','business_entries':[public]}],
                                            'build_context':{'go':shutil.which('go'),'goos':'linux','tags':[]}})
        self.first = {'file':'back/app.go','symbol':'State.Apply','test':'TestRun/path'}
        self.region = {'entry':public['entry'],'function_id':'f'}
        self.plan = dict(task_id='task',task_plan=self.task,first_entry=self.first,functions=[{'id':'f'}],
                         regional_sve=self.region)
        self.plan_ref = self.save('plan.json',self.plan)
        self.raw = {'plan_sha256':self.plan_ref['sha256'],'result_tree':self.tree,'entries':[]}
        self.actual = self.save('raw.json',self.raw)
        self.receipt = self.save('tested.json',{'runner':{'native':True},'activation':'cpu_profile','status':'passed'})
        self.resources = {'plan':self.plan_ref,'use':self.actual,'first_entry_receipt':self.receipt}
        # The production signature validator and native profiler have separate real ELF regressions.
        self.validation = self.enter_patch('plan9_first_entry.validate')
        self.enter_patch('plan9_resources.load_plan').return_value = self.plan

    def enter_patch(self, target):
        p = patch(target)
        self.addCleanup(p.stop)
        return p.start()

    def save(self, name, data):
        p = self.ws.root/name
        write_json(p,data)
        return ref(self.ws,p)

    def bind(self, evidence=None):
        return bind_use(self.ws, evidence or self.resources, self.tree, ['TestRun/path'])

    def test_unchanged_method_and_real_renamed_alias_survive_record_and_replay(self):
        bound = self.bind()
        self.assertEqual(bound['submitted_use'], self.actual)
        self.assertEqual(read_json(verify_ref(self.ws,self.actual)), self.raw)
        self.assertEqual(self.bind(bound), bound)
        self.validation.assert_called_with(self.ws,self.plan,self.plan_ref,self.receipt,self.tree,None)
        actual = read_json(verify_ref(self.ws,bound['use']))
        entry = integration_for(self.region,actual['entries'])
        self.assertEqual(entry['target'],{'file':'back/app.go','symbol':'State.Apply','first_line':3,'last_line':5,
                                         'sha256':hashlib.sha256(self.method.encode()).hexdigest()})
        self.assertEqual(entry['dispatch_tests'],['TestRun/path'])
        self.assertEqual(entry['first_entry_receipt'],self.receipt)
        wrong = {**entry,'target':{**entry['target'],'symbol':'Handle.Apply'}}
        with self.assertRaises(WorkspaceError):
            self.bind({**self.resources,'use':self.save('wrong.json',{**self.raw,'entries':[wrong]})})
        with self.assertRaises(WorkspaceError):
            self.bind({**bound,'use':self.save('swapped.json',{**self.raw,'entries':[]})})
        with self.assertRaises(WorkspaceError):
            self.bind({**self.resources,'use':self.save('other-plan.json',{**self.raw,'plan_sha256':'0'*64})})
        with self.assertRaises(WorkspaceError):
            self.bind({**self.resources,'use':self.save('other-tree.json',{**self.raw,'result_tree':'0'*40})})

    def test_failed_evidence_or_emulation_cannot_materialize_an_entry(self):
        qemu = self.save('qemu.json',dict(runner={'path':'qemu-aarch64'},activation='cpu_profile'))
        with self.assertRaisesRegex(WorkspaceError,'native first-entry'):
            self.bind({**self.resources,'first_entry_receipt':qemu})
        self.validation.side_effect = WorkspaceError('different tree')
        with self.assertRaisesRegex(WorkspaceError,'different tree'):
            self.bind()
        self.assertFalse((self.ws.root/'reports/plan9-entry-uses').exists())

    def test_result_tree_retargets_public_alias(self):
        (self.ws.repo/'public/api.go').write_text('package public\ntype Handle struct{}\nfunc (*Handle) Apply() int { return 9 }\n')
        self.ws.git('add','.')
        self.tree = self.ws.index_tree(self.ws.repo)
        changed = self.save('changed.json',{**self.raw,'result_tree':self.tree})
        with self.assertRaisesRegex(WorkspaceError,'different method'):
            self.bind({**self.resources,'use':changed})


if __name__ == '__main__':
    unittest.main()
