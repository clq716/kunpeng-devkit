"""Keep an exported Go alias as the workload identity and bind its actual method body."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_tasks import business_entry_reviews
from plan9_workspace import Workspace, WorkspaceError


class EntryAlias(unittest.TestCase):
    def test_alias_resolution_uses_the_frozen_receiver_and_target_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            for directory in ('back', 'public'):
                (repo / directory).mkdir(parents=True, exist_ok=True)
            (repo/'go.mod').write_text('module example.invalid/fixture\n\ngo 1.16\n')
            (repo/'back/base.go').write_text('package engine\ntype State struct{}\n')
            for arch in ('arm64','amd64'):
                (repo/'back'/f'run_{arch}.go').write_text('package engine\nfunc (s *State) Apply() {}\n')
            (repo/'public/api.go').write_text('package frontend\nimport impl "example.invalid/fixture/back"\ntype Handle = impl.State\n')
            subprocess.run(['git','init','-q',repo], check=True)
            ws = Workspace(root,repo)
            ws.env['GOROOT'] = str(root / 'sdk-from-another-shell')
            ws.git('add','.')
            ws.git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','baseline')
            base = ws.git('rev-parse','HEAD')
            name = 'frontend.Handle.Apply'
            row = {'entry':name, 'file':'public/api.go','symbol':'Handle.Apply','functions':['body']}
            task = {'id':'main','functions':['body'],'business_entries':[row],'entry_trials':[{'entry':name}]}
            def check(new=True):
                return business_entry_reviews(ws, {'main':task}, {}, {'workloads':[{'entry':name}]}, True, base,
                        trial_context={'go':shutil.which('go'),'goos':'linux','tags':[]}, new_trials=new)
            self.assertEqual(check(False), [])  # Previously frozen workload remains readable.
            with self.assertRaisesRegex(WorkspaceError, r'fixture/back.State.Apply at back/run_arm64.go:2'):
                check()
            row.update(source_file='public/api.go',file='back/run_arm64.go',symbol='State.Apply')
            self.assertEqual(check(), [])
            row['file'] = 'back/run_amd64.go'
            with self.assertRaisesRegex(WorkspaceError,'target Go method set'):
                check()


if __name__ == '__main__':
    unittest.main()
