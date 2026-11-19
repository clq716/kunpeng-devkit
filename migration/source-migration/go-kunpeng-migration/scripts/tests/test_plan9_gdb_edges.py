"""Test linked instruction decoding, target ambiguity and the native GDB collector's stop handling."""

from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from plan9_gdb_edges import branch_target, check_step, instructions, main

BASE = 0x400000
START = BASE + 0x100
FIRST, SECOND = START + 8, START + 12


def fixture(path, last=0xd4000001, status=0):
    # mov x0,#2; subs x0,x0,#1; tbz x0,#0,exit; cbnz x0,subs; exit: exit(status).
    words = [0xd2800040, 0xf1000400, 0x36000040, 0xb5ffffc0,
             0xd2800000 | status << 5, 0xd2800ba8, last]
    code = struct.pack("<7I", *words)
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    header = struct.pack("<16sHHIQQQIHHHHHH", ident, 2, 183, 1, START, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    length = 0x100 + len(code)
    segment = struct.pack("<IIQQQQQQ", 1, 5, 0, BASE, BASE, length, length, 4096)
    path.write_bytes((header + segment).ljust(0x100, bytes(1)) + code)
    path.chmod(0o755)
    return [{"kind": "ordinary-direct", "pc": FIRST, "target_pc": START + 16,
             "taken": "first:t", "fallthrough": "first:f"},
            {"kind": "ordinary-direct", "pc": SECOND, "target_pc": START + 4,
             "taken": "second:t", "fallthrough": "second:f"}]


class GdbEdgesTest(unittest.TestCase):
    def test_pending_sides_and_final_machine_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "fixture"
            rows = fixture(binary)
            probes = instructions(binary, rows, {"first:t", "second:f"})
            self.assertEqual([p["sides"] for p in probes], [{"taken": "first:t"}, {"fallthrough": "second:f"}])
            self.assertEqual(branch_target(0x20, 0x54ffffe0), 0x1c)  # B.EQ backward
            for word in [0xd61f0000, 0x14000002, 0x5400004e]:
                with self.assertRaises(ValueError):
                    branch_target(0x20, word)
            rows[0]["target_pc"] += 4
            with self.assertRaisesRegex(ValueError, "linked instruction"):
                instructions(binary, rows, {"first:t"})
            rows[0]["kind"] = "exclusive-region"
            self.assertEqual(instructions(binary, rows, {"first:t"}), [])

    def test_cross_thread_frame_and_interrupted_steps_are_discarded(self):
        initial = {"pid": 1100, "inferior": 1, "ptid": [1100, 1103, 0], "sp": 2000, "pc": 80}
        after = dict(initial, pc=92)
        self.assertEqual(check_step(initial, after, 92, True), "taken")
        for changed in [{"ptid": [1100, 1104, 0]}, {"pid": 1000}, {"sp": 2104}, {"pc": 96}]:
            with self.assertRaises(ValueError):
                check_step(initial, dict(after, **changed), 92, True)
        with self.assertRaises(ValueError):
            check_step(initial, after, 92, False)
        with self.assertRaises(ValueError):
            check_step(initial, dict(after, pc=84), 84, True)

    def test_timeout_ends_debug_session_and_retains_only_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = fixture(root / "program")
            store = root / "checkpoints"
            out = store / "batch"
            for name, body in {
                "context": {"host": "fixture", "isa": "arm64", "dispatch": "default", "toolchain": "pinned",
                            "vl_bytes": None, "environment": {}, "gdb_version": "test"},
                "targets": {"outcomes": ["first:t"]},
                "case": {"argv": [], "branches": rows},
                "plan": {"schema_version": 1, "binary": "program", "probes": [], "inventory": "targets",
                         "context": "context", "cases": [{"id": "test", "tests": ["TestFixture"],
                                                         "targets": ["first:t"], "inputs": ["case"]}]},
            }.items():
                (root / name).write_text(json.dumps(body))
            shim = root / "slow-debugger"
            shim.write_text("#!/usr/bin/env python3\n"
                            "import os,subprocess,time\nfrom pathlib import Path\n"
                            "proc=subprocess.Popen(['sleep','60'],preexec_fn=os.setpgrp)\n"
                            "Path('child-pid').write_text(str(proc.pid))\ntime.sleep(60)\n")
            shim.chmod(0o755)
            args = ["collector", str(root / "plan"), "--case", "test", "--store", str(store),
                    "--out", str(out), "--driver", str(root / "case"), "--gdb", str(shim), "--timeout", "1"]
            with patch("plan9_gdb_edges.platform.machine", return_value="aarch64"), patch.object(sys, "argv", args):
                with self.assertRaises(SystemExit) as failed, redirect_stderr(StringIO()) as diagnostic:
                    main()
                self.assertIn("GDB timed out", diagnostic.getvalue())
            self.assertEqual(failed.exception.code, 1)
            self.assertFalse((out / "trace.json").exists())
            self.assertTrue((out / "gdb.log").is_file())
            child_stat = Path("/proc") / (root / "child-pid").read_text() / "stat"
            deadline = time.monotonic() + 2
            while True:
                try:
                    if child_stat.read_text().split(") ")[-1][0] == "Z":
                        break
                except FileNotFoundError:
                    break
                self.assertLess(time.monotonic(), deadline, "debugged process survived timeout")
                time.sleep(0.01)

    def test_live_adjacent_breakpoints_exits_and_signal(self):
        gdb = os.environ.get("PLAN9_TEST_GDB") or shutil.which("gdb-multiarch")
        qemu = os.environ.get("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64")
        if not (gdb and qemu):
            self.skipTest("requires an AArch64-capable GDB and qemu-aarch64")
        with tempfile.TemporaryDirectory(prefix="plan9-gdb-") as tmp:
            root = Path(tmp)
            binary = root / "fixture"
            for last, status, budget, hits in (
                    (0xd4000001, 0, 8, ["first:f", "first:t", "second:t"]),
                    (0xd4000001, 0, 1, ["first:f", "second:t"]),
                    (0xd4000001, 1, 8, []),
                    (0xd4200000, 0, 8, [])):  # BRK -> SIGTRAP after legitimate hits
                rows = fixture(binary, last, status)
                probes = instructions(binary, rows, {"first:t", "first:f", "second:t", "second:f"})
                request = {"probes": probes, "case_key": "collector-regression", "hit_limit": budget}
                script = root / "driver.py"
                script.write_text("import sys,gdb,json\nsys.dont_write_bytecode=True\nfrom pathlib import Path\n"
                                  "sys.path.insert(0, %r)\nfrom plan9_gdb_edges import collect\n"
                                  "result=collect(gdb,%r,'continue')\n"
                                  "Path('result.json').write_text(json.dumps(result))\n" % (str(SCRIPTS), request))
                # A private socket avoids collisions with other QEMU runs.
                sock = root / "gdb.sock"
                sock.unlink(missing_ok=True)
                result_file = root / "result.json"
                result_file.unlink(missing_ok=True)
                with subprocess.Popen([qemu, "-g", str(sock), str(binary)], cwd=root,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as emulator:
                    try:
                        deadline = time.monotonic() + 4
                        while not sock.exists() and emulator.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.025)
                        self.assertTrue(sock.exists(), "QEMU user mode requires -g UNIX_SOCKET support")
                        log = subprocess.run([gdb, "-nx", "-q", "--batch", str(binary),
                                              "-ex", "target remote " + str(sock), "-x", str(script)],
                                             cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             timeout=15, text=True)
                        self.assertTrue(result_file.exists(), log.stdout)
                        result = json.loads(result_file.read_text())
                        self.assertEqual(result["hits"], hits, result)
                        self.assertEqual(result["trace_complete"], bool(hits), result)
                        self.assertEqual(result["inferior_exit"], None if last != 0xd4000001 else status)
                    finally:
                        if emulator.poll() is None:
                            emulator.kill()


if __name__ == "__main__":
    unittest.main()
