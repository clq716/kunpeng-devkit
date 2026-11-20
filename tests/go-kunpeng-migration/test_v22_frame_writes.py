"""Cross-assemble actual bytes for scalar and vector frame stores; fixtures live outside the skill."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_frame_writes import from_source
from plan9_workspace import WorkspaceError


class FrameStores(unittest.TestCase):
    go = shutil.which("go")

    def object_code(self, instructions):
        asm = '#include "textflag.h"\nTEXT ·candidate(SB), NOSPLIT, $128-0\n' + instructions + "\nRET\n"
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            (cwd / "candidate.s").write_text(asm)
            env = {**os.environ, "GOARCH": "arm64", "GOOS": "linux", "GOFLAGS": ""}
            sdk = subprocess.check_output([self.go, "env", "GOROOT"], env=env, text=True).strip()
            subprocess.run([self.go, "tool", "asm", "-I", str(Path(sdk) / "pkg/include"),
                            "-o", "candidate.o", "candidate.s"], cwd=cwd, env=env, check=True)
            listing = subprocess.check_output([self.go, "tool", "objdump", "candidate.o"], cwd=cwd,
                                              env=env, text=True)
        return listing, asm

    def check(self, instructions):
        dump, src = self.object_code(instructions)
        from_source(dump, src, "candidate")

    def test_two_independently_generated_native_failure_shapes(self):
        stores = (
            "MOVD RSP, R13\nMOVD $0, R20\nWORD $0xe55441a6 // SVE: st1w {z6.s}, p0, [x13, x20, lsl #2]",
            "MOVD RSP, R14\nWORD $0xe540e1c6 // SVE: st1w {z6.s}, p0, [x14]",
        )
        for ins in stores:
            with self.subTest(ins=ins), self.assertRaisesRegex(WorkspaceError, "saved return PC"):
                self.check(ins)

    def test_local_frame_and_bounded_index_and_caller_owned_store(self):
        self.check("MOVD R0, scratch-8(SP)\nADD $16, RSP, R13\nAND $15, R0, R20\n"
                   "WORD $0xe55441a6 // SVE: st1w {z6.s}, p0, [x13, x20, lsl #2]\nMOVD R0, (R1)")

    def test_branch_and_spill_must_preserve_possible_frame_alias(self):
        with self.assertRaisesRegex(WorkspaceError, "saved return PC"):
            self.check("MOVD R1, R14\nCBNZ R0, commit\nMOVD RSP, R14\ncommit:\n"
                       "MOVD R14, 24(RSP)\nMOVD 24(RSP), R13\nMOVW R2, (R13)")

    def test_dominating_unsigned_guard_proves_a_shifted_loop_index(self):
        loop = ("ADD $16, RSP, R14\nMOVD $0, R2\nloop:\nCMP $15, R2\nBHI done\n"
                "LSL $2, R2, R5\nADD R5, R14, R5\nMOVW R4, (R5)\n"
                "ADD $1, R2, R2\nB loop\ndone:")
        self.check(loop)
        # The public condition must dominate the store. A second predecessor
        # reaching the shift with an unrestricted input invalidates the proof.
        with self.assertRaisesRegex(WorkspaceError, "saved return PC"):
            self.check("ADD $16, RSP, R14\nCBNZ R0, unchecked\nCMP $15, R2\nBHI done\n"
                       "unchecked:\nLSL $2, R2, R5\nADD R5, R14, R5\nMOVW R4, (R5)\ndone:")
        with self.assertRaisesRegex(WorkspaceError, "saved return PC"):
            self.check("ADD $16, RSP, R14\nMOVD $0x3ffffffffffffffc, R2\n"
                       "LSL $2, R2, R5\nADD R5, R14, R5\nMOVW R4, (R5)")

    def test_compiler_frame_pointer_and_second_text_are_checked(self):
        obj, src = self.object_code("MOVD R29, R14\nADD $8, R14, R14\nMOVW R2, (R14)")
        self.assertRegex(obj, r"SUB \$8, RSP, R29")
        with self.assertRaisesRegex(WorkspaceError, "saved return PC"):
            from_source(obj, src, "candidate")
        safe, _ = self.object_code("MOVW R2, (R3)")
        # The first TEXT can return normally even when the second TEXT corrupts
        # a saved register. Real Go objects have independent address spaces.
        with self.assertRaisesRegex(WorkspaceError, "saved return PC"):
            from_source(safe + "\n" + obj, src, "candidate")

    def test_encoded_row_must_match_object(self):
        dump, src = self.object_code("WORD $0xe540e1c6 // SVE: st1w {z6.s}, p0, [x14]")
        with self.assertRaisesRegex(WorkspaceError, "differs from the linked word"):
            from_source(dump, src.replace("0xe540e1c6", "0xe540e1c7"), "candidate")
