"""Reproduce the two native package asmdecl rejects through the candidate composer."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_callable import bind_callable, check_indexed_displacements
from plan9_workspace import WorkspaceError


class FrameOperands(unittest.TestCase):
    go = shutil.which("go")

    def test_actual_writer_failure_sites_are_rejected_before_emitting_a_candidate(self):
        fixtures = (
            ("EncodeTokensArchV3SVE_f00d9d6a77039d2a04f1e8714ef2363f", "$64-48", "R14", "R14"),
            ("EncodeTokensArchV4SVE_1469b82a12fd3fdb9dad32258d6e438a", "$128-48", "R1", "R9"),
        )
        for name, frame, first, last in fixtures:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                recipe = {"schema_version": 1, "route": "plan9", "blocks": [],
                          "model_scope": "complete_loop", "model_callable": {"source_symbol": name},
                          "model_frame_operands": 1, "model_frame_writes": 1,
                          "asm_source": "asm.in", "go_source": "go.in"}
                (root / "recipe.json").write_text(json.dumps(recipe))
                decl = f"package trial\nfunc {name}(hist *histogram, tokens []token, buf *BitBuf) (tokenNum int)\n"
                (root / "go.in").write_text(decl)
                # Original generated ABI declarations and both failing return stores from the recorded trees.
                asm = f'#include "textflag.h"\nTEXT ·{name}(SB), NOSPLIT, {frame}\n'
                asm += f"MOVD {first}, ret+40(FP)\nRET\nMOVD {last}, ret+40(FP)\nRET\n"
                (root / "asm.in").write_text(asm)
                argv = [sys.executable, "-B", str(SCRIPTS / "plan9_blocks.py"), "compose", "--phase", "4",
                        "--recipe", str(root / "recipe.json"), "--package", "trial", "--function", name,
                        "--go", self.go, "--go-version", subprocess.check_output([self.go, "env", "GOVERSION"], text=True).strip().removeprefix("go"), "--output", str(root / "out")]
                rejected = subprocess.run(argv, text=True, capture_output=True)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("tokenNum+40(FP)", rejected.stderr)
                self.assertFalse(list((root / "out").glob("*manifest*")))
                (root / "asm.in").write_text(asm.replace("ret+40(FP)", "tokenNum+40(FP)"))
                passed = subprocess.run(argv, text=True, capture_output=True)
                self.assertEqual(passed.returncode, 0, passed.stderr)
                manifest = json.loads(next((root / "out").glob("*manifest.json")).read_text())
                self.assertEqual(manifest["callable"]["frame_operands"], 1)
                self.assertEqual(manifest["callable"]["frame_writes"], 1)

    def test_displacement_silently_lost_in_register_offset_load(self):
        for addr in ("32(R12)(R5<<1)", "-0x20(RSP)(R2)"):
            with self.subTest(addr=addr), self.assertRaisesRegex(WorkspaceError, "separate base"):
                check_indexed_displacements("MOVHU " + addr + ", R7")
        check_indexed_displacements("ADD $32, R12, R8\nMOVHU (R8)(R5<<1), R7")
        check_indexed_displacements("MOVHU 0(R8)(R5<<1), R7\nMOVHU 32(R12), R7")

    def test_unnamed_returns_subfields_and_unknown_project_value_types(self):
        def check(expr, ops):
            decl = "package trial\nfunc compute" + expr + "\n"
            asm = "TEXT ·compute(SB),NOSPLIT,$0-0\n" + "\n".join(ops) + "\nRET\n"
            bind_callable(asm, decl, "trial", "compute", self.go, check_frame=True)
        check("([]byte) (uint32,uint64)", ["MOVD arg_len+8(FP), R1", "MOVD R2, ret1+32(FP)"])
        check("(p state) (result []byte)", ["MOVD p_field+8(FP), R1", "MOVD R2, result_len+32(FP)"])
        check("(p *state, index []uint32) (next int)", ["MOVD argframe+0(FP), R1", "MOVD R2,next+32(FP)"])
        with self.assertRaisesRegex(WorkspaceError, r"next\+32\(FP\)"):
            check("(p *state, index []uint32) (next int)", ["MOVD R0,next+24(FP)"])
        with self.assertRaisesRegex(WorkspaceError, "Unknown ABI0"):
            check("(p state) (next int)", ["MOVD R0,ret+40(FP)"])
