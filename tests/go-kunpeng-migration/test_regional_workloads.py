"""Rare source paths may need their own input at the same public entry."""
from copy import deepcopy
import unittest

from test_complete_loop import HERE
from plan9_auto_plan import trial_for_region
from plan9_workspace import WorkspaceError


class RegionalWorkload(unittest.TestCase):
    def setUp(self):
        self.trial = {'inputs': ['common', 'rare', 'source1', 'source2', 'fields'],
                      'comparison': {'input': 'common', 'source_oracle': 'source1',
                                     'source_effect_fields': 'fields', 'benchmark': 'BenchmarkPublic'},
                      'first_entry': {'symbol': 'Write', 'test': 'TestCommon'},
                      'region_workloads': {'tail': {'input': 'rare', 'source_oracle': 'source2',
                                          'source_effect_fields': 'fields', 'first_entry': {'test': 'TestTail'}}}}

    def test_all_arms_take_one_workload_and_other_regions_keep_their_binding(self):
        old = deepcopy(self.trial)
        result = trial_for_region(self.trial, 'tail')
        self.assertEqual(result['comparison'], {**self.trial['comparison'], 'input': 'rare', 'source_oracle': 'source2'})
        self.assertEqual(result['first_entry'], {'symbol': 'Write', 'test': 'TestTail'})
        self.assertIs(trial_for_region(self.trial, 'whole'), self.trial)
        self.assertEqual(old, self.trial)

    def test_cannot_inherit_or_drop_the_original_source_oracle(self):
        del self.trial['region_workloads']['tail']['source_oracle']
        with self.assertRaisesRegex(WorkspaceError, 'own source oracle'):
            trial_for_region(self.trial, 'tail')

    def test_rejects_unfrozen_input_and_changed_production_entry(self):
        choice = self.trial['region_workloads']['tail']
        choice['input'] = 'other'
        with self.assertRaisesRegex(WorkspaceError, 'frozen inputs'):
            trial_for_region(self.trial, 'tail')
        choice['input'] = 'rare'
        choice['first_entry']['symbol'] = 'Close'
        with self.assertRaisesRegex(WorkspaceError, 'same production'):
            trial_for_region(self.trial, 'tail')
