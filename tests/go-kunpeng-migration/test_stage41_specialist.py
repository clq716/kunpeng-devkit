"""The installed child skill and a running plan can be at different revisions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import patch

from generation_trials import SCRIPTS
import plan9_stage41 as specialist
from plan9_workspace import Workspace, WorkspaceError, verify_ref


class FrozenSpecialist(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(['git', 'init', '-q', self.root / 'candidate'], check=True)
        self.ws = Workspace(self.root, 'candidate')
        self.installed = self.root / 'SKILL.md'
        handler = patch.object(specialist, 'INSTRUCTIONS', self.installed)
        handler.start()
        self.addCleanup(handler.stop)

    def test_updates_affect_new_freezes_only(self):
        def write_contract(body):
            self.installed.write_text(f'Overview\n{specialist.BEGIN}\n{body}\n{specialist.END}\n')

        write_contract('Use predication to protect the final access.')
        original = specialist.freeze_specialist(self.ws)
        self.assertEqual(specialist.freeze_specialist(self.ws), original)
        write_contract('Choose the predicate width from the element size.')
        updated = specialist.freeze_specialist(self.ws)
        self.assertNotEqual(original, updated)
        self.assertEqual(specialist.specialist_contract(self.ws, original)['instructions'],
                         'Use predication to protect the final access.')
        self.assertEqual(specialist.specialist_contract(self.ws, updated)['instructions'],
                         'Choose the predicate width from the element size.')
        verify_ref(self.ws, updated).write_text('{}')
        with self.assertRaises(WorkspaceError):
            specialist.specialist_contract(self.ws, updated)

    def test_missing_or_multiple_instruction_blocks_cannot_disappear_from_worker_context(self):
        block = f'{specialist.BEGIN}\nGenerate bounded code.\n{specialist.END}'
        for content in ('Descriptive prose only', block + '\n' + block, specialist.BEGIN + specialist.END):
            with self.subTest(content=content):
                self.installed.write_text(content)
                with self.assertRaisesRegex(WorkspaceError, 'generation contract'):
                    specialist.freeze_specialist(self.ws)
