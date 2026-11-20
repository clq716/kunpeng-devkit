"""Native regression for independent loop scopes. Set PLAN9_CFG_EXTRACTOR to the built skill extractor."""
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))

from plan9_loop_compare import validate
from plan9_tasks import create_handoff
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


class LoopComparison(unittest.TestCase):
    def test_public_entry_and_helper_only_regression(self):
        parent_dir = os.environ.get("PLAN9_LOOP_TEST_RESULTS")
        if parent_dir:
            root = Path(tempfile.mkdtemp(dir=parent_dir, prefix="native-"))
            print("Regression artifacts:", root, flush=True)
        else:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            root = Path(tmp.name)
        work = root / "work"
        work.mkdir()
        fixture = HERE / "loop-comparison"
        go = Path(shutil.which("go")).resolve()
        project = work / "project"
        shutil.copytree(fixture, project)
        # Pilot and comparison must select exactly the writable fixture subtest, including its literal dot.
        with (project / "scan_test.go").open("a") as driver:
            driver.write("""
func TestNestedScan(t *testing.T) {
    t.Run("entryXcase", func(t *testing.T) { t.Fatal("sibling was selected") })
    t.Run("entry.case", TestScan)
}
""")
        subprocess.run(["git", "init", "-q", project], check=True)
        ws = Workspace(work, project)
        ws.git("add", ".")
        tree = ws.index_tree(project)
        extractor = os.environ.get("PLAN9_CFG_EXTRACTOR") or shutil.which("plan9-cfg")
        self.assertTrue(extractor, "Set PLAN9_CFG_EXTRACTOR to the built migration CFG extractor")
        with (work / "cfg.json").open("wb") as out:
            subprocess.run([extractor, "--root", fixture, "--amd64", "scan_amd64.s"], stdout=out, check=True)
        write_json(work / "hints.json", {"build_context": {"goos": "linux", "goarches": ["amd64", "arm64"],
                   "tags": [], "evidence": "Native same-entry regression with an amd64 source function"}})
        create_handoff(work, fixture, "cfg.json", "hints.json", "handoff.json")
        source, = read_json(work / "handoff.json")["functions"]
        outer = next(loop for loop in source["loop_candidates"]
                     if any(c["region_id"].startswith("bounded-first-difference:") for c in loop["children"]))
        local = next(c for c in outer["children"] if c["region_id"].startswith("bounded-first-difference:"))
        writes = [f"{e['block']}:{e['line']}:{e['kind']}" for e in outer["effects"]
                  if e["kind"] == "write" and e["line"] not in local["source_lines"]]
        self.assertEqual(len(writes), 1)
        rng = random.Random(8742)
        data = bytearray()
        for i in range(1024):
            key = rng.randbytes(32)
            other = bytearray(key)
            if i % 33 < 32:
                other[i % 33] ^= 0x81
            data.extend(key + other)
        (work / "input.bin").write_bytes(data + b"final")
        spec = {"function_id": source["id"], "region_id": outer["region_id"], "entry": "Scan", "package": ".",
                "test": "TestNestedScan/entry.case", "benchmark": "BenchmarkScan", "switch_env": "RECORD_SCAN_MODE",
                "local_region_ids": [local["region_id"]], "effects": writes, "input": ref(ws, "input.bin")}
        def compare(name, result_tree):
            write_json(work / (name + ".json"), {**spec, "result_tree": result_tree})
            return subprocess.run([sys.executable, "-B", SCRIPTS / "plan9_loop_compare.py", "run",
                                   "--work-dir", work, "--repo", project, "--spec", name + ".json",
                                   "--output", name, "--go", go, "--samples", "3", "--benchtime", "80ms"],
                                  text=True, capture_output=True)
        good = compare("positive", tree)
        self.assertEqual(good.returncode, 0, good.stderr)
        receipt = json.loads(good.stdout)["receipt"]
        binding = dict(function_id=source["id"], region_id=outer["region_id"], result_tree=tree,
                       entry="Scan", child_ids=[local["region_id"]], effect_ids=writes)
        measured = validate(ws, receipt, **binding)
        self.assertEqual(set(measured["median_ns_op"]), {"original", "whole", "local"})
        with self.assertRaises(WorkspaceError):
            validate(ws, receipt, **{**binding, "region_id": local["region_id"]})

        # The reference tail in Scan still produces the correct FINAL result.
        # Only the snapshot taken at the actual outer return exposes the false implementation.
        (project / "whole_amd64.go").write_text("""package recordscan
func whole(src, dst []byte, count int) progress {
    _ = local(src[:32], src[32:64])
    return progress{}
}
""")
        ws.git("add", "whole_amd64.go")
        bad = compare("helper-only", ws.index_tree(project))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("before returning", bad.stderr)
        from plan9_loop_compare import trial
        raw = [trial(work / "helper-only" / (mode + ".jsonl"), spec, mode)
               for mode in ("original", "local", "whole")]
        self.assertEqual(len({(r["output_sha256"], r["state_sha256"], r["consumed"]) for r in raw}), 1)
        self.assertFalse((work / "helper-only/receipt.json").exists())


if __name__ == "__main__":
    unittest.main()
