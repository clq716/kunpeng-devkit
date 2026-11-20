"""Regression for the production SVE instruction witness. Run the native case on Linux/ARM64."""

import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))

from plan9_loop_compare import modes
from plan9_vector_activity import active_lanes, full_vector_operand, linked_sites, measure, predicate_operand, verify
from plan9_workspace import Workspace, ref


class VectorEntry(unittest.TestCase):
    def test_instruction_and_lane_granularity(self):
        self.assertIsNone(predicate_operand("ptrue p0.b"))
        self.assertIsNone(full_vector_operand("ptrue p0.b"))
        self.assertIsNone(full_vector_operand("eor z1.d, z0.d, z0.d"))
        self.assertIsNone(full_vector_operand("dup z3.s, #1"))
        self.assertEqual(full_vector_operand("add z2.s, z1.s, z0.s"), {"register": "z2", "after": True})
        self.assertIsNone(predicate_operand("cntp x2, p0, p1.b"))
        self.assertEqual(predicate_operand("st1w {z1.s}, p3, [x5]"), ("p3", 4))
        self.assertEqual(predicate_operand("ld1b {z0.d}, p0/z, [x3]"), ("p0", 8))
        self.assertEqual(active_lanes(bytes([0x0e, 0]), 4), 0)
        self.assertEqual(active_lanes(bytes([0x11, 1]), 4), 3)
        self.assertEqual(modes({"trial_kind": "region"}), ("original", "local"))

    def test_integer_reductions_use_only_active_source_lanes(self):
        from plan9_vector_activity import reduction_operand
        from plan9_vector_use import reduction_value
        self.assertEqual(reduction_operand("umaxv b0, p0, z2.b")["reduction"]["source"], "z2")
        self.assertIsNone(reduction_operand("umaxv b0, p0, z0.b"))
        self.assertIsNone(reduction_operand("umaxv s0, p0, z2.b"))
        raw = bytes([0xfe, 0xff, 4, 0, 2, 0, 200, 0] + [0] * 8)
        self.assertEqual(reduction_value(raw, b"\x15\x00", 2, "smaxv"), b"\x04\x00")
        self.assertEqual(reduction_value(raw, b"\x15\x00", 2, "umaxv"), b"\xfe\xff")
        with self.assertRaises(ValueError):
            reduction_value(raw, b"\x00\x00", 2, "umaxv")

    def test_unrelated_symbol_and_source_range_are_not_accepted(self):
        mapping = "TEXT pkg.read(SB) /src/read.s\n read.s:3 0x100 d503201f NOP\n read.s:4 0x104 a4034000 ?\n"
        dis = " 104: a4034000 ld1b {z0.b}, p0/z, [x0, x3]"
        target = dict(file="read.s", first_line=3, last_line=3)
        with self.assertRaises(ValueError):
            linked_sites(mapping, dis, target, "pkg.read")
        target["last_line"] = 4
        with self.assertRaises(ValueError):
            linked_sites(mapping, dis, target, "pkg.other")
        self.assertEqual(linked_sites(mapping, dis, target, "pkg.read")[0]["offset"], 4)

    @unittest.skipUnless(platform.machine() in ("aarch64", "arm64"), "requires native Linux/arm64 SVE")
    def test_live_predicate_and_off_control(self):
        import ctypes
        if not ctypes.CDLL(None).getauxval(16) & (1 << 22):
            self.skipTest("requires Linux HWCAP_SVE")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            src = root / "src"
            src.mkdir()
            subprocess.run(["git", "init", "-q", src], check=True)
            ws = Workspace(root, src)
            (src / "go.mod").write_text("module test.example/lanes\n\ngo 1.16\n")
            (src / "read.go").write_text("""package lanes
import ("bytes"; "os"; "path/filepath")
func vector(src, dst []byte)
func discarded(src []byte)
func maximum(src []byte) (result byte)
//go:noinline
func Reduced(src []byte) byte {return maximum(src)}
//go:noinline
func First(src []byte) byte {
    dst:=make([]byte,len(src))
    vector(src,dst)
    return dst[0]
}
//go:noinline
func Read(src []byte, out *bytes.Buffer) {
    dst := make([]byte,len(src))
    switch os.Getenv("LANE_MODE") {
    case "local": vector(src,dst)
    case "empty": vector(src[:0],dst); copy(dst,src)
    case "dead": vector(src,dst); copy(dst,src)
    case "discarded": discarded(src); copy(dst,src)
    case "ignored":
        if filepath.Base(os.Getenv("PLAN9_ENTRY_INPUT"))=="different" {vector(src,dst)} else {copy(dst,src)}
    case "alternate":
        if src[0]=='x' { vector(src,dst) } else { copy(dst,src) }
    case "overwritten":
        vector(src,dst)
        if src[0]!='x' { copy(dst,src) }
    default: copy(dst,src)
    }
    out.Write(dst)
}
""")
            # The vector writes the caller's bytes. The dead mode deliberately overwrites
            # every byte with an independent scalar copy, after the same vector sites.
            (src / "read_arm64.s").write_text("""#include "textflag.h"
TEXT ·vector(SB),NOSPLIT,$0-48
    MOVD src_base+0(FP), R0
    MOVD src_len+8(FP), R2
    MOVD $0, R3
    WORD $0x25221c60 // whilelo p0.b,x3,x2
    WORD $0xa4034000 // ld1b {z0.b},p0/z,[x0,x3]
    MOVD dst_base+24(FP), R1
    WORD $0xe4034020 // st1b {z0.b},p0,[x1,x3]
    WORD $0x04bf5024 // rdvl x4,#1
    CMP R4, R2
    BLT done
    WORD $0x85804000 // ldr z0, [x0]
    WORD $0xe5804020 // str z0, [x1]
done:
    RET

TEXT ·discarded(SB),NOSPLIT,$0-24
    MOVD src_base+0(FP), R0
    MOVD src_len+8(FP), R2
    MOVD $0, R3
    WORD $0x25221c60 // whilelo p0.b,x3,x2
    WORD $0xa4034000 // ld1b {z0.b},p0/z,[x0,x3]
    RET

TEXT ·maximum(SB),NOSPLIT,$0-25
    MOVD src_base+0(FP), R0
    MOVD src_len+8(FP), R2
    MOVD $0, R3
    WORD $0x25221c60 // whilelo p0.b,x3,x2
    WORD $0xa4034002 // ld1b {z2.b},p0/z,[x0,x3]
    WORD $0x04092040 // umaxv b0,p0,z2.b
    WORD $0x9e660001 // fmov x1,d0
    MOVB R1, result+24(FP)
    RET
""")
            (src / "read_test.go").write_text("""package lanes
import ("testing"; "os"; "bytes"; "crypto/sha256")
func TestReduced(t *testing.T) {
    input,err:=os.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"));if err!=nil{t.Fatal(err)}
    var want byte;for _,b:=range input{if b>want{want=b}}
    if got:=Reduced(input);got!=want{t.Fatalf("returned %d instead of %d",got,want)}
}
func TestFirst(t *testing.T) {
    input,err:=os.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"))
    if err!=nil {t.Fatal(err)}
    if got:=First(input);got!=input[0] {t.Fatalf("returned %d",got)}
}
func TestRead(t *testing.T) {
    t.Run("adjacent", func(t *testing.T) { t.Fatal("unselected test ran") })
    t.Run("bounded.7", func(t *testing.T) {
        input,err:=os.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"))
        if err!=nil {t.Fatal(err)}
        if os.Getenv("LANE_MODE")=="ignored" {input=[]byte("abcdefg")}
        var dst bytes.Buffer
        Read(input, &dst)
        if sha256.Sum256(dst.Bytes())!=sha256.Sum256(input) {t.Fatal("output bytes")}
    })
}
""")
            (root / "input").write_bytes(b"abcdefg")
            go = Path(shutil.which("go")).resolve()
            env = dict(os.environ, PLAN9_ENTRY_INPUT=str(root / "input"))
            binary = root / "entry.test"
            subprocess.run([go, "test", "-c", "-o", binary, "."], cwd=src, env=env, check=True)
            spec = {"entry": "Read", "test": "TestRead/bounded.7", "package": ".", "input": ref(ws, root / "input")}
            targets = {"read-bytes": {"file": "read_arm64.s", "symbol": "vector", "first_line": 7, "last_line": 7}}
            for mode in ("original", "local"):
                try:
                    proof = measure(ws, root, binary, src, go, {**env, "LANE_MODE": mode}, [], spec, mode, targets)
                except ValueError:
                    for log in sorted(root.glob(mode + "-*.log")):
                        print(log.read_text(), file=sys.stderr)
                    raise
                verify(ws, proof, ref(ws, binary), spec, mode, targets)
            import json
            event = json.loads((root / "local-sve.json").read_text())["read-bytes"]
            self.assertEqual(active_lanes(bytes.fromhex(event["predicate_hex"]), 1), 7)
            from plan9_vector_use import check_pair
            from plan9_workspace import read_json, verify_ref
            from copy import deepcopy
            effect = proof["effects"]["read-bytes"]
            clean = read_json(verify_ref(ws,effect["control"]["trace"]))
            changed = read_json(verify_ref(ws,effect["intervention"]["trace"]))
            pair_args = (proof["entry"],effect["site"],spec["test"],proof["binary_sha256"],effect["occurrence"])
            extra = deepcopy(clean)
            extra["before"]["bytes.Buffer.Write[aux]"] = {"size":1,"sha256":"0"*64}
            self.assertEqual(check_pair(extra,changed,*pair_args),effect["observable"])
            wrong = deepcopy(changed)
            wrong["before"][effect["observable"]] = {"size":1,"sha256":"0"*64}
            with self.assertRaises(ValueError):
                check_pair(extra,wrong,*pair_args)
            discarded = root / "discarded"
            discarded.mkdir()
            dead_target = {"read-bytes": dict(targets["read-bytes"], symbol="discarded", first_line=19, last_line=26)}
            with self.assertRaisesRegex(ValueError, "no data exit"):
                measure(ws, discarded, binary, src, go, {**env, "LANE_MODE": "discarded"}, [], spec, "local", dead_target)
            dead = root / "dead"
            dead.mkdir()
            with self.assertRaisesRegex(ValueError, "No SVE value changed the public result"):
                measure(ws, dead, binary, src, go, {**env, "LANE_MODE": "dead"}, [], spec, "local", targets)
            first = root / "return"
            first.mkdir()
            result_spec = dict(spec,entry="First",test="TestFirst")
            returns = measure(ws,first,binary,src,go,env,[],result_spec,"local",targets)
            verify(ws,returns,ref(ws,binary),result_spec,"local",targets)
            self.assertTrue(returns["effects"]["read-bytes"]["observable"].startswith("result "))

            reduced = root / "reduced"
            reduced.mkdir()
            reduction_spec = dict(spec, entry="Reduced", test="TestReduced")
            source_lines = (src / "read_arm64.s").read_text().splitlines()
            line = next(i for i, asm in enumerate(source_lines, 1) if "umaxv b0" in asm)
            target = {"max": dict(targets["read-bytes"], symbol="maximum", first_line=line, last_line=line)}
            reduced_proof = measure(ws, reduced, binary, src, go, env, [], reduction_spec, "local", target)
            verify(ws, reduced_proof, ref(ws, binary), reduction_spec, "local", target)
            effect = reduced_proof["effects"]["max"]
            base = read_json(verify_ref(ws, effect["control"]["trace"]))
            changed = read_json(verify_ref(ws, effect["intervention"]["trace"]))
            self.assertNotEqual(base["reduction_result"], changed["reduction_result"])
            self.assertTrue(effect["observable"].startswith("result "))
            changed["reduction_result"] = base["reduction_result"]
            with self.assertRaisesRegex(ValueError, "scalar reduction"):
                check_pair(base, changed, reduced_proof["entry"], effect["site"], reduction_spec["test"],
                           reduced_proof["binary_sha256"], effect["occurrence"])

            # The public code returns the right byte and reaches the same SVE load,
            # but a zero-length predicate must never satisfy the activity obligation.
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(ValueError):
                measure(ws, empty, binary, src, go, {**env, "LANE_MODE": "empty"}, [], spec, "local", targets)
            self.assertFalse((empty / "local-sve.json").exists())

            # Use a different frozen input only under its own recorded identity.
            # One primary misses the kernel; the other reaches it but discards its result.
            second = root / "different"
            second.write_bytes(b"xyzABCD")
            secondary_spec = dict(spec, activity_input=ref(ws, second))
            for route in ("alternate", "overwritten"):
                with self.subTest(route=route):
                    destination = root / route
                    destination.mkdir()
                    evidence = measure(ws, destination, binary, src, go, {**env, "LANE_MODE": route},
                                       [], secondary_spec, "local", targets)
                    verify(ws, evidence, ref(ws, binary), secondary_spec, "local", targets)
                    self.assertEqual(evidence["effects"]["read-bytes"]["input"], secondary_spec["activity_input"])
                    self.assertEqual("read-bytes" in json.loads((destination / "local-sve.json").read_text()),
                                     route == "overwritten")
                    self.assertEqual("primary_effect_unproven" in evidence, route == "overwritten")
                    evidence["effects"]["read-bytes"]["input"] = spec["input"]
                    with self.assertRaises(ValueError):
                        verify(ws, evidence, ref(ws, binary), secondary_spec, "local", targets)

            ignored = root / "ignored-file"
            ignored.mkdir()
            evidence = measure(ws, ignored, binary, src, go, {**env, "LANE_MODE":"ignored"}, [], secondary_spec,
                               "local", targets)
            with self.assertRaisesRegex(ValueError, "alternate fixture was not observed"):
                verify(ws, evidence, ref(ws,binary),secondary_spec,"local",targets)

            # Whole-register loads have no predicate. Use two input payloads at one PC.
            vector_length = ctypes.CDLL(None).prctl(51, 0, 0, 0, 0) & 0xffff
            self.assertIn(vector_length, range(16, 257, 16))
            (root / "full-a").write_bytes(b"a" * vector_length)
            (root / "full-b").write_bytes(b"ab" * (vector_length // 2))
            spec.update(input=ref(ws, root / "full-a"), activity_input=ref(ws, root / "full-b"))
            targets["read-bytes"].update(first_line=13, last_line=13)
            out = root / "full"
            out.mkdir()
            proof = measure(ws, out, binary, src, go, {**env, "LANE_MODE": "local"}, [], spec, "local", targets)
            verify(ws, proof, ref(ws, binary), spec, "local", targets)
            self.assertNotEqual(json.loads((out / "local-sve.json").read_text())["read-bytes"]["data_sha256"],
                                json.loads((out / "local-paired-sve.json").read_text())["read-bytes"]["data_sha256"])


if __name__ == "__main__":
    unittest.main()
