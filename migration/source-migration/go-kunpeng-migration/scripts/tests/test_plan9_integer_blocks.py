"""Compare composed register operations with their Go contracts on Linux/arm64."""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest


BLOCKS = Path(__file__).resolve().parents[1] / "plan9_blocks.py"
DECLARATIONS = """package bounds

func inside(value, base, span uint64) (accepted uint64)
func shift(value, count uint64) (result uint64)
func commit(dst *byte, available, word, bits uint64) (residue, remaining, written uint64)
func exact(dst *byte, available, word, bits uint64) (residue, remaining, written uint64)
"""
HOST = """#include "textflag.h"
TEXT ·inside(SB), NOSPLIT, $0-32
    MOVD value+0(FP), R0
    MOVD base+8(FP), R1
    MOVD span+16(FP), R2
    // BLOCK: rangeCheck
    MOVD $1, R3
    MOVD R3, accepted+24(FP)
    RET
outside:
    MOVD ZR, accepted+24(FP)
    RET

TEXT ·shift(SB), NOSPLIT, $0-24
    MOVD value+0(FP), R0
    MOVD count+8(FP), R1
    // BLOCK: shiftValue
    MOVD R1, result+16(FP)
    RET
"""
WRITER_HOST = """
TEXT ·NAME(SB), NOSPLIT, $0-56
    MOVD dst+0(FP), R0
    MOVD available+8(FP), R1
    MOVD word+16(FP), R2
    MOVD bits+24(FP), R3
    // BLOCK: SLOT
    MOVD R2, residue+32(FP)
    MOVD R3, remaining+40(FP)
    MOVD R4, written+48(FP)
    RET
"""
HOST += WRITER_HOST.replace("·NAME", "·commit").replace("BLOCK: SLOT", "BLOCK: packedBytes")
HOST += WRITER_HOST.replace("·NAME", "·exact").replace("BLOCK: SLOT", "BLOCK: exactBytes")
CHECK = """package bounds

import "testing"

func TestRegisterBoundaries(t *testing.T) {
    edges := []uint64{0, 1, 2, 3, 4, 31, 32, 63, 64, 65, 127, 128, 255, 256,
        0x7fffffff, 0x80000000, 0xfffffffe, 0xffffffff, 1 << 32, 1 << 63, ^uint64(0)}
    for _, value := range edges {
        for _, count := range edges {
            if got, want := shift(value, count), value << count; got != want {
                t.Fatalf("%#x << %d = %#x, want %#x", value, count, got, want)
            }
        }
        for _, base := range edges {
            for _, span := range edges {
                want := uint32(value) - uint32(base) < uint32(span)
                if got := inside(value, base, span); (got == 1) != want || got > 1 {
                    t.Fatalf("value=%#x base=%#x span=%#x: got %d, want %t", value, base, span, got, want)
                }
            }
        }
    }
}

func TestPackedCommit(t *testing.T) {
    checkCommit(t, commit, true)
    checkCommit(t, exact, false)
}

func checkCommit(t *testing.T, emit func(*byte, uint64, uint64, uint64) (uint64, uint64, uint64), scratch bool) {
    t.Helper()
    for bits := uint64(0); bits <= 65; bits++ {
        for available := uint64(0); available <= 9; available++ {
            var buf [12]byte
            for i := range buf { buf[i] = 0xa5 }
            before := buf
            word := uint64(0xfedcba9876543210) & ((uint64(1) << bits) - 1)
            gotWord, gotBits, gotBytes := emit(&buf[1], available, word, bits)
            want := uint64(0)
            if bits <= 64 && available >= bits / 8 && (!scratch || available >= 8) { want = bits / 8 }
            if gotBytes != want || gotWord != word >> (8*want) || gotBits != bits - 8*want {
                t.Fatalf("bits=%d available=%d: residue=%x remaining=%d written=%d", bits, available, gotWord, gotBits, gotBytes)
            }
            for i, b := range buf {
                switch {
                case i >= 1 && uint64(i-1) < want:
                    if b != byte(word >> uint(8*(i-1))) { t.Fatalf("wrong byte %d: %x", i, b) }
                case !scratch || want == 0 || i == 0 || i >= 9:
                    if b != before[i] { t.Fatalf("bits=%d available=%d: changed guard byte %d", bits, available, i) }
                }
            }
        }
    }
}
"""


class IntegerBlocksTest(unittest.TestCase):
    def test_generated_operations_match_go_at_boundaries(self):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain unavailable")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "go.mod").write_text("module example.test/bounds\n\ngo 1.16\n")
            (root / "host.s").write_text(HOST)
            (root / "decls.go").write_text(DECLARATIONS)
            (project / "bounds_test.go").write_text(CHECK)
            blocks = [
                {"id": "rangeCheck", "template_id": "u32-wrapped-range",
                 "bindings": {"value": "R0", "base": "R1", "span": "R2", "scratch": "R0", "outside": "outside"},
                 "conditions_checked": {"relation": "Test reference compares wrapped low words, rejecting equality.",
                                        "flags": "Both successors return constants."},
                 "live_registers": ["R1", "R2"], "live_flags": False},
                {"id": "shiftValue", "template_id": "u64-shift-left-zero",
                 "bindings": {"value": "R0", "count": "R1", "result": "R1"},
                 "conditions_checked": {"count": "Go uses a full uint64 count.", "flags": "Only the result is returned."},
                 "live_registers": ["R0"], "live_flags": False},
                {"id": "packedBytes", "template_id": "bitbuf-commit-le64",
                 "bindings": {"dst": "R0", "available": "R1", "word": "R2", "bits": "R3",
                              "written": "R4", "shift": "R5", "label": "pack"},
                 "conditions_checked": {"packing": "The test masks off unused high bits.",
                                        "writable_extent": "The supplied count fits within the array.",
                                        "trailing_effects": "Only the committed prefix and outer guards are observable.",
                                        "progress": "The caller checks consumed bytes and residual state."},
                 "live_registers": ["R0", "R1"], "live_flags": False},
                {"id": "exactBytes", "template_id": "bitbuf-commit-le-exact",
                 "bindings": {"dst": "R0", "available": "R1", "word": "R2", "bits": "R3",
                              "written": "R4", "index": "R5", "label": "exactPack"},
                 "conditions_checked": {"packing": "The input word contains only its valid low bits.",
                                        "writable_extent": "The named range lies within the supplied buffer.",
                                        "progress": "All complete bytes are eligible to flush. The caller checks residual state."},
                 "live_registers": ["R0", "R1"], "live_flags": False},
            ]
            recipe = {"schema_version": 1, "route": "plan9", "asm_source": "host.s",
                      "go_source": "decls.go", "blocks": blocks}
            (root / "recipe.json").write_text(json.dumps(recipe))
            env = {**os.environ, "GOOS": "linux", "GOARCH": "arm64", "CGO_ENABLED": "0", "GOTOOLCHAIN": "local"}
            subprocess.run([sys.executable, "-B", BLOCKS, "compose", "--recipe", root / "recipe.json",
                            "--package", "bounds", "--function", "inside", "--go", go, "--phase", "4",
                            "--output", project], env=env, check=True, stdout=subprocess.DEVNULL)
            binary = root / "bounds.test"
            subprocess.run([go, "test", "-c", "-o", binary, "."], cwd=project, env=env, check=True)
            native = sys.platform == "linux" and platform.machine().lower() in ("arm64", "aarch64")
            runner = os.getenv("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64")
            if not native and not runner:
                self.skipTest("Built ARM64 candidate. Native ARM64 or qemu-aarch64 is needed to run it.")
            subprocess.run([*([] if native else [runner]), binary, "-test.run=^Test(RegisterBoundaries|PackedCommit)$"],
                           check=True)


if __name__ == "__main__":
    unittest.main()
