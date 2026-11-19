"""Run the same Stage 6 CLI the migration summary uses, including an applyable manual patch."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "migration_report_patch.py"


class ReportPatchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.repo = self.work / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.file = self.repo / "[public].go"
        self.file.write_text("package public\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.target = self.work / "reports" / "migration.patch"
        self.target.parent.mkdir()

    def git(self, *cmd):
        return subprocess.check_output(["git", "-C", str(self.repo), *cmd], text=True)

    def run_report(self, paths):
        return subprocess.run([sys.executable, "-B", TOOL, "--work-dir", self.work, "--repo",
                               self.repo, "--base", self.base, "--", *paths], capture_output=True, text=True)

    def test_go_project_exports_exact_literal_path(self):
        self.file.write_text("package public\nconst Updated = true\n")
        result = self.run_report([self.file.name])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["patch"]["path"], "reports/migration.patch")
        self.assertIn("+const Updated = true", self.target.read_text())

    def test_scoped_plan9_cannot_publish_by_omitting_assembly_from_patch_list(self):
        asm = self.repo / "copy_amd64.s"
        asm.write_text("TEXT ·copy(SB),4,$0-0\n\tRET\n")
        self.git("add", asm.name)
        self.git("commit", "-qm", "source assembly")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.file.write_text("package public\nconst Updated = true\n")
        self.target.write_text(self.git("diff", self.base))
        self.git("apply", "--reverse", "--check", self.target)
        for paths in ([], [self.file.name]):
            with self.subTest(paths=paths):
                result = self.run_report(paths)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stderr)["status"], "unpublished")
                self.assertIn("plan9-publication", result.stderr)

    def test_new_untracked_assembly_also_uses_publication_check(self):
        (self.repo / "copy_arm64.s").write_text("TEXT ·copy(SB),4,$0-0\n\tRET\n")
        self.assertIn("plan9-publication", self.run_report([]).stderr)

    def test_binary_on_source_path_is_refused(self):
        self.file.write_bytes(b"\x00\x00")
        self.assertIn("binary", self.run_report([self.file.name]).stderr)
        self.assertFalse(self.target.exists())
