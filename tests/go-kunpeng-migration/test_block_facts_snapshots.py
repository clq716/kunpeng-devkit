import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))
from plan9_block_facts import FactsError, pin_facts, run
from plan9_workspace import WorkspaceError, verify_ref


class BlockFactsSnapshots(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.ws = SimpleNamespace(path=lambda path: self.work / path)
        self.projects = [root / name for name in ("first-checkout", "second-checkout")]
        source = b"TEXT block(SB),$0-0\n RET\n"
        for project in self.projects:
            project.mkdir()
            (project / "block.s").write_bytes(source)
        function = {"id": "amd64:block.s:block(SB)", "file": "block.s", "name": "block",
                    "line": 1, "entry": "b000", "goarch": "amd64", "edges": [],
                    "blocks": [{"id": "b000", "start_line": 2, "end_line": 2,
                                "instructions": [{"op": "RET", "args": [], "line": 2, "text": "RET"}]}]}
        self.cfg = self.work / "cfg.json"
        self.cfg.write_text(json.dumps({"functions": [function], "source_sha256":
                            {"block.s": hashlib.sha256(source).hexdigest()}}))

    def generate(self, project):
        args = [sys.executable, SCRIPTS / "plan9_block_facts.py", "--cfg", self.cfg,
                "--project-root", project, "--work-dir", self.work, "--function", "block"]
        return Path(json.loads(subprocess.check_output(args))["facts"])

    def test_concurrent_checkouts_and_repeated_cli_runs_remain_verifiable(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(self.generate, self.projects * 2))
        self.assertEqual(paths[:2], paths[2:])
        self.assertNotEqual(paths[0], paths[1])
        for project, path in zip(self.projects, paths):
            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            self.assertEqual(path.name, sha + ".facts.json")
            self.assertEqual(verify_ref(self.ws, {"path": path.relative_to(self.work), "sha256": sha}), path)
            self.assertEqual(json.loads(raw)["source"]["path"], str(project / "block.s"))

    def test_old_seal_accepts_only_its_exact_archived_bytes(self):
        paths = [self.generate(project) for project in self.projects]
        # Reproduce the historical shared filename after a later checkout replaced its bytes.
        legacy = self.work / "asm_graph/semantics" / ("a" * 64 + ".facts.json")
        legacy.write_bytes(paths[1].read_bytes())
        def old_ref(snapshot):
            return {"path": str(legacy.relative_to(self.work)), "sha256": snapshot.name.split(".")[0]}
        for path in paths:
            self.assertEqual(verify_ref(self.ws, old_ref(path)), path)
        self.assertEqual(legacy.read_bytes(), paths[1].read_bytes())
        paths[0].write_bytes(b"invalid archived bytes")
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            verify_ref(self.ws, old_ref(paths[0]))
        paths[0].unlink()
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            verify_ref(self.ws, old_ref(paths[0]))
        self.assertEqual(legacy.read_bytes(), paths[1].read_bytes())

    def test_content_address_and_explicit_destination_never_replace_conflicting_bytes(self):
        raw = b"original"
        snapshot = pin_facts(self.work, raw)
        snapshot.write_bytes(b"corrupt")
        with self.assertRaisesRegex(FactsError, "differ"):
            pin_facts(self.work, raw)
        self.assertEqual(snapshot.read_bytes(), b"corrupt")
        dest = self.work / "pinned.json"
        def generate(project):
            return run(SimpleNamespace(project_root=project, work_dir=self.work, cfg=self.cfg,
                                       function="block"), output=dest)
        generate(self.projects[0])
        first = dest.read_bytes()
        with self.assertRaisesRegex(FactsError, "differ"):
            generate(self.projects[1])
        self.assertEqual(dest.read_bytes(), first)


if __name__ == "__main__":
    unittest.main()
