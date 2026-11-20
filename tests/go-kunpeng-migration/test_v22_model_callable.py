"""Check the declared ABI name, the single returned callable and the real Go object."""

import shutil
from pathlib import Path
from types import SimpleNamespace
import unittest

from test_complete_loop import SCRIPTS
from plan9_callable import bind_callable
from plan9_templates import Plan9Error, assembler_context, final_assembly
from plan9_workspace import WorkspaceError


class Callable(unittest.TestCase):
    asm = '#include "textflag.h"\nTEXT ·scanData(SB), NOSPLIT, $0-0\n    RET\n'
    decl = 'package kernel\n// 注释：scanData stays here.\n//go:noescape\nfunc scanData()\n'
    go = shutil.which('go')

    def bind(self, asm, decl):
        return bind_callable(asm, decl, 'kernel', 'trial', self.go, source_symbol='scanData')

    def test_one_pair_renamed_without_touching_any_other_text(self):
        asm, decl, original = self.bind(self.asm, self.decl)
        self.assertEqual(original, 'scanData')
        self.assertEqual(asm, self.asm.replace('·scanData', '·trial'))
        self.assertEqual(decl, self.decl.replace('func scanData', 'func trial'))
        self.assertEqual(self.bind(asm, decl), (asm, decl, 'trial'))

    def test_ambiguous_wrong_package_or_wrong_symbol_returns_diagnostic(self):
        for asm, decl in [(self.asm*2, self.decl), (self.asm, self.decl+'func another()\n'),
                          (self.asm, self.decl.replace('func scanData', 'func other')),
                          (self.asm.replace('scanData','another'), self.decl.replace('scanData','another')),
                          (self.asm, self.decl.replace('package kernel','package other')),
                          (self.asm, self.decl+'//go:linkname scanData somewhere.else\n'),
                          (self.asm, self.decl+'var wrapper = scanData\n'),
                          (self.asm+'    CALL ·scanData(SB)\n', self.decl),
                          (self.asm, self.decl.replace('func scanData()', 'func scanData() {}'))]:
            with self.subTest(asm=asm, decl=decl), self.assertRaises(WorkspaceError):
                self.bind(asm, decl)

    def test_object_with_second_text_introduced_by_preprocessor_is_rejected(self):
        args = SimpleNamespace(go=self.go, go_version=None, build_cwd=str(Path.cwd()), asmflag=[])
        ctx = assembler_context(args)
        asm, _, _ = self.bind(self.asm, self.decl)
        self.assertTrue(final_assembly(asm, {'min_go':'1.16'}, args, ctx, None, callable_name='trial').endswith('.trial'))
        hidden = asm + '#define ENTRY TEXT\nENTRY ·another(SB), NOSPLIT, $0-0\n    RET\n'
        with self.assertRaisesRegex(Plan9Error, 'object contains'):
            final_assembly(hidden, {'min_go':'1.16'}, args, ctx, None, callable_name='trial')


if __name__ == '__main__':
    unittest.main()
