"""One real inner alternative suffices for the local arm, including overlapping choices."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_comparison_plan import prepare_comparison
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


class ComparisonChoice(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        subprocess.run(['git', 'init', '-q', str(root / 'repo')], check=True)
        self.ws = Workspace(root, 'repo')
        self.folder = root / 'comparison'
        self.plan = {'path': 'active', 'sha256': 'ab'}
        self.job = dict(isa='sve', scope='complete_loop', function_id='scan', region_id='outer', attempt={})
        self.entry = dict(function_id='scan', entry='Write', comparison=dict(input={}, package='.',
                          benchmark='BenchmarkWrite', switch_env='SCAN_MODE'))
        self.saved = dict(task_plan=self.plan, inputs=[{}], regional_sve={'entry': 'Write'},
                          first_entry={'test': 'TestWrite', 'overlays': []})
        self.loop = {'children': [{'region_id': 'prefix', 'source_lines': [2, 3]},
                                  {'region_id': 'overlap', 'source_lines': [2, 3, 4]}],
                     'effects': [{'block': 'b', 'line': i, 'kind': 'write'} for i in [3, 4, 5]]}

    def child(self, name, entry='Write', plan=None):
        receipt = {'path': name, 'sha256': name}
        directory = self.ws.path(f'reports/plan9-candidates/{name}/1')
        directory.mkdir(parents=True)
        write_json(directory/'plan.json', {'task_plan': plan or self.plan, 'regional_sve': {'entry': entry}})
        resource = ref(self.ws, directory/'plan.json')
        write_json(directory/'replay.json', {'status': 'recorded', 'resources': {'plan': resource,
                                                                                 'generation_attempt': receipt}})
        return dict(function_id='scan', region_id=name, status='generated', candidate_id=name,
                    revision=1, resource_plan=resource, isa='sve', receipt=receipt)

    def prepare(self, jobs):
        prepare_comparison(self.ws, self.job, jobs, {}, {'result_tree': 'tree'}, self.saved,
                           self.loop, self.folder, {'entry_trials': [self.entry]})
        return read_json(self.folder/'spec.json')

    def test_one_recorded_inner_leaves_siblings_independent_and_outer_effects_observable(self):
        spec = self.prepare([self.child('overlap', entry='Flush'), self.child('prefix')])
        self.assertEqual(spec['local_region_ids'], ['prefix'])
        self.assertEqual(set(spec['local_archives']), {'prefix'})
        self.assertEqual(spec['require_sve'], ['local', 'whole'])
        self.assertEqual(spec['effects'], ['b:3:write', 'b:4:write', 'b:5:write'])
        self.assertEqual(spec['outer_effects'], ['b:4:write', 'b:5:write'])
        self.assertEqual(len(self.loop['children']), 2)

    def test_foreign_generation_and_unrelated_region_cannot_take_the_local_arm(self):
        with self.assertRaisesRegex(WorkspaceError, 'one scheduled'):
            self.prepare([self.child('prefix', plan={'path': 'another'}), self.child('elsewhere')])
        self.assertFalse(self.folder.exists())
