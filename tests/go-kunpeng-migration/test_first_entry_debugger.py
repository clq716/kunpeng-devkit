"""A rare call must execute in the scheduled differential on the linked binary."""

import hashlib
import json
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

from plan9_entry_trace import MARKER, check, instruction, mapping_matches, path_matches, request
from plan9_first_entry import MissingActivationSample, observed, sampled_entry
from plan9_workspace import WorkspaceError

PKG = "example.org/route"
ENTRY = dict(symbol="Writer.Write", test="TestDispatch/rare", writable_fixture={"path": "fixture"},
             implementation=dict(file="rare_arm64.s", symbol="·rare"))


class DebuggerEntry(unittest.TestCase):
    def test_exact_symbol_and_stack_and_relocation(self):
        mapping = "TEXT example.org/route.rare.abi0(SB) /src/rare_arm64.s\n rare_arm64.s:4 0x100 d503201f NOP\n"
        site = instruction(mapping, PKG, ENTRY["implementation"])
        spec = dict(site=site, package=PKG, entry=PKG + ".Writer.Write", test=ENTRY["test"])
        frames = [PKG + ".rare", PKG + ".Writer.Write", PKG + ".TestDispatch.func1", "testing.tRunner"]
        self.assertTrue(path_matches(frames, spec))
        self.assertFalse(path_matches(frames[1:], spec))
        self.assertFalse(path_matches([frames[0], *frames[2:]], spec))
        self.assertFalse(path_matches([*frames[:2], PKG + ".TestDispatchFake", frames[-1]], spec))
        self.assertFalse(path_matches([frames[0], frames[2], frames[1], frames[3]], spec))
        with self.assertRaises(WorkspaceError):
            instruction(mapping, PKG, {**ENTRY["implementation"], "file": "wrong.s"})
        with self.assertRaises(WorkspaceError):
            instruction(mapping * 2, PKG, ENTRY["implementation"])
        loaded = dict(start=0x704000, end=0x705000, offset=0x4000)
        self.assertTrue(mapping_matches(loaded, 0x704100, 0x4100))
        self.assertFalse(mapping_matches(loaded, 0x704104, 0x4100))

    def test_valid_profile_is_sufficient_and_malformed_profile_cannot_fall_back(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "traces.log"
            frames = [PKG + ".rare.abi0", PKG + ".(*Writer).Write", PKG + ".TestDispatch.func1"]
            prefix = "Type: cpu\n-----+-----\n"
            log.write_text(prefix + "  1000ns " + "\n".join(frames))
            sampled_entry(log, PKG, PKG, ENTRY)
            log.write_text(prefix + "  1000ns unrelated")
            with self.assertRaises(MissingActivationSample):
                sampled_entry(log, PKG, PKG, ENTRY)
            log.write_text("not an actual CPU trace\n")
            with self.assertRaises(WorkspaceError) as error:
                sampled_entry(log, PKG, PKG, ENTRY)
            self.assertNotIsInstance(error.exception, MissingActivationSample)

    @unittest.skipUnless(platform.system() == "Linux" and platform.machine() in ("aarch64", "arm64"),
                         "requires native Linux/arm64")
    def test_live_named_subtest_same_elf_and_wrong_paths(self):
        go, debugger = shutil.which("go"), shutil.which("gdb")
        self.assertTrue(go and debugger, "requires Go and GDB")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {**os.environ, "CGO_ENABLED": "0", "GOMAXPROCS": "1"}
            (root / "go.mod").write_text("module " + PKG + "\n\ngo 1.16\n")
            (root / "route.go").write_text("""package route
type Writer struct{}
func rare() int
//go:noinline
func (*Writer) Write(use bool) int {
    if use { return rare() }
    return 7
}
""")
            (root / "rare_arm64.s").write_text("""#include "textflag.h"
TEXT ·rare(SB),NOSPLIT,$0-8
    MOVD $7, R0
    MOVD R0, ret+0(FP)
    RET
""")
            (root / "route_test.go").write_text("""package route
import ("os"; "testing")
func TestDispatch(t *testing.T) {
    w := new(Writer)
    if w.Write(true) != 7 { t.Fatal("parent") }
    t.Run("rare", func(t *testing.T) {
        mode := os.Getenv("RARE_ROUTE")
        if w.Write(mode != "parent" && mode != "direct") != 7 { t.Fatal("wrong result") }
        if mode == "direct" && rare() != 7 { t.Fatal("direct") }
        if mode == "fail" { t.Fatal("differential failed after instruction") }
        if mode != "missing-marker" {
            t.Log("PLAN9_WRITABLE_OK")
            t.Log(`PLAN9_FIRST_ENTRY {"entry":"Writer.Write","implementation":"·rare","candidate_calls":1,"checked_cases":1}`)
        }
    })
}
""")
            binary = root / "candidate.test"
            subprocess.run([go, "test", "-c", "-o", binary, "."], check=True, cwd=root, env=env, timeout=120)
            dump = subprocess.check_output([go, "tool", "objdump", "-s", r"^example\.org/route\.rare(\.abi0)?$",
                                            binary], cwd=root, env=env)
            (root / "linked.log").write_bytes(dump)
            spec = request(root, PKG, PKG, ENTRY)
            req = root / "activation-request.json"
            req.write_text(json.dumps(spec))
            log = root / "activation-debug.jsonl"
            evidence = root / "activation-pc.json"
            for mode in ("hit", "parent", "direct", "fail", "missing-marker"):
                with self.subTest(mode=mode):
                    if evidence.exists():
                        evidence.unlink()
                    proc = subprocess.run([go, "tool", "test2json", "-p", ".", debugger, "-nx", "-nh", "--batch",
                                           "-q", "-iex", "set auto-load off", "-x", SCRIPTS / "plan9_entry_trace.py",
                                           "--args", binary, "-test.v", "-test.count=1",
                                           "-test.run=^TestDispatch$/^rare$"], cwd=root,
                                          env={**env, "RARE_ROUTE": mode, "PLAN9_FIRST_ENTRY_REQUEST": str(req)},
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
                    log.write_bytes(proc.stdout)
                    if mode in ("parent", "direct", "fail"):
                        self.assertNotEqual(proc.returncode, 0, proc.stdout)
                        self.assertFalse(evidence.exists())
                        continue
                    self.assertEqual(proc.returncode, 0, proc.stdout)
                    check(root, PKG, PKG, ENTRY)
                    if mode == "missing-marker":
                        with self.assertRaises(WorkspaceError):
                            observed(log, ENTRY)
                        continue
                    self.assertEqual(observed(log, ENTRY)["candidate_calls"], 1)
                    original = json.loads(evidence.read_text())
                    for patch in ({"word": "ffffffff"}, {"pc": original["pc"] + 4}, {"test": "TestDispatch/other"},
                                  {"binary_sha256": "0" * 64}, {"next_pc": original["pc"]}, {"frames": []}):
                        evidence.write_text(json.dumps({**original, **patch}))
                        witness = MARKER + hashlib.sha256(evidence.read_bytes()).hexdigest()
                        events = [json.loads(row) for row in proc.stdout.splitlines()]
                        for row in events:
                            if row.get("Output", "").startswith(MARKER):
                                row["Output"] = witness + "\n"
                        log.write_text("\n".join(map(json.dumps, events)))
                        with self.assertRaises(WorkspaceError):
                            check(root, PKG, PKG, ENTRY)


if __name__ == "__main__":
    unittest.main()
