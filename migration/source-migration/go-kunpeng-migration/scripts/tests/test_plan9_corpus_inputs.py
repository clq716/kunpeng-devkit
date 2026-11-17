"""Regression coverage for frozen inputs and corpus source boundaries."""

from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plan9_corpus_inputs import build_context, discover_projects, prepare_project


ASSEMBLY = "#include \"textflag.h\"\n\nTEXT ·test(SB), NOSPLIT, $0-0\n\tRET\n"


class BuildContextTests(unittest.TestCase):
    def test_constraints_distinguish_default_and_conditional_inputs(self):
        cases = [
            ("foo_linux_amd64.s", "//go:build !purego\n", "selected"),
            ("foo_amd64.s", "//go:build amd64.v1 && gc\n", "selected"),
            ("foo_amd64.s", "//go:build amd64.v3\n", "conditional"),
            ("foo_windows_amd64.s", "//go:build linux\n", "excluded"),
            ("foo_arm64.s", "", "excluded"),
            ("foo_linux_amd64.s", "//go:build go1.23 && !cgo\n", "conditional"),
            ("foo_linux_amd64.s", "//go:build neon || coverage\n", "conditional"),
            ("foo_linux_amd64.s", "//go:build linux &&\n", "unknown"),
            ("foo_linux_amd64.s", "// +build windows\n\n", "excluded"),
            ("foo_linux_amd64.s", "// +build windows\n", "selected"),
            ("_foo_linux_amd64.s", "", "excluded"),
            ("foo_amd64_test.s", "", "selected"),
            ("foo_amd64.s", "/*\n//go:build windows\n*/\n", "selected"),
        ]
        for name, header, expected in cases:
            with self.subTest(name=name, header=header):
                self.assertEqual(build_context(PurePosixPath(name), header + ASSEMBLY)["linux_amd64"], expected)

    def test_architecture_proof_requires_more_than_the_name_amd64_in_build_line(self):
        path = PurePosixPath("foo.s")
        weak = build_context(path, "//go:build linux || amd64\n" + ASSEMBLY)
        strong = build_context(path, "//go:build linux && amd64\n" + ASSEMBLY)
        self.assertFalse(weak["requires_amd64"])
        self.assertTrue(strong["requires_amd64"])


class CorpusInputsTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True).stdout

    def write(self, path, text):
        destination = self.repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        repos = self.root / "repos"
        repos.mkdir()
        self.repo = repos / "fixture"
        self.repo.mkdir()
        self.git("init", "-q")
        self.write("go.mod", "module example.test/main\n")
        self.write("nested/go.mod", "module example.test/nested\n")
        self.write("nested/headers/context.h", "#define SOME_FLAG 1\n")
        self.write("nested/package/stub.go", "package selected\nfunc test()\n")
        self.write("nested/package/stub_arm64.go", "package selected\n")
        self.write("nested/package/stub_test.go", "package selected\n")
        self.write("nested/package/default_amd64.s", '#include "../headers/context.h"\n' + ASSEMBLY)
        self.write("nested/package/conditional_amd64.s", "//go:build go1.32\n\n" + ASSEMBLY)
        self.write("nested/package/external.S", ".text\n")
        self.write("nested/package/unclassified.asm", "test PROC\n")
        self.write("nested/package/raw_amd64.s", ASSEMBLY + "\tBYTE $0x90\n" * 20)
        self.write("nested/package/only_a_comment_amd64.s", "/*\n" + ASSEMBLY + "*/\n")
        self.write("nested/package/no_arch.s", ASSEMBLY)
        self.write("nested/no-gofiles/no_context_amd64.s", ASSEMBLY)
        (self.repo / "nested/package/link_amd64.s").symlink_to("default_amd64.s")
        self.git("add", "--all")
        self.git("-c", "user.name=Corpus Test", "-c", "user.email=corpus-test@example.test", "commit", "-qm", "fixture")
        self.revision = self.git("rev-parse", "HEAD").decode().strip()
        self.work = self.root / "results"
        self.extractor = self.root / "extractor"
        self.extractor.write_text("test-only extractor placeholder\n", encoding="utf-8")
        self.extractor.chmod(0o700)

    def fake_cfg(self, project_root, cfg_work, extractor, revision, selected, timeout):
        self.assertEqual(revision, self.revision)
        self.assertEqual([row["path"] for row in selected], ["nested/package/default_amd64.s"])
        self.assertEqual((project_root / "nested/package/stub.go").read_text(), "package selected\nfunc test()\n")
        self.assertTrue((project_root / "nested/headers/context.h").is_file())
        self.assertTrue((project_root / "nested/go.mod").is_file())
        self.assertFalse((project_root / "go.mod").exists())
        self.assertFalse((project_root / "nested/package/stub_test.go").exists())
        cfg_work.mkdir()
        (cfg_work / "cfg.json").write_text("{}\n", encoding="utf-8")
        (cfg_work / "cfg.md").write_text("graph\n", encoding="utf-8")
        return {"status": "complete", "json": "cfg/cfg.json", "markdown": "cfg/cfg.md"}

    def test_freezes_git_content_and_rebuilds_a_modified_cached_view(self):
        self.write("nested/package/stub.go", "package dirty_worktree\n")
        self.write("nested/package/untracked_amd64.s", ASSEMBLY)
        self.git("add", "nested/package/stub.go")
        self.assertEqual(discover_projects(self.repo.parent), [self.repo])
        with patch("plan9_corpus_inputs.run_cfg", side_effect=self.fake_cfg) as runner:
            first = prepare_project(self.repo, self.work, self.extractor)
            self.assertEqual(first["status"], "complete")
            self.assertFalse(first["cache_hit"])
            self.assertTrue(Path(first["cfg_path"]).is_file())
            by_name = {Path(row["path"]).name: row["status"] for row in first["inventory"]}
            self.assertEqual(by_name, {
                "conditional_amd64.s": "conditional-build-context", "default_amd64.s": "linux-amd64-plan9",
                "external.S": "external-assembler", "link_amd64.s": "non-regular-source",
                "no_arch.s": "architecture-review", "no_context_amd64.s": "go-package-context-review",
                "only_a_comment_amd64.s": "assembly-dialect-review", "raw_amd64.s": "encoded-native-review",
                "unclassified.asm": "unsupported-assembly-suffix",
            })
            self.assertTrue(prepare_project(self.repo, self.work, self.extractor, revision=self.revision)["cache_hit"])
            self.assertEqual(runner.call_count, 1)
            (Path(first["project_root"]) / "nested/package/stub.go").write_text("broken cache\n", encoding="utf-8")
            self.assertFalse(prepare_project(self.repo, self.work, self.extractor)["cache_hit"])
            self.assertEqual(runner.call_count, 2)
            self.extractor.write_text("new extractor identity\n", encoding="utf-8")
            self.assertFalse(prepare_project(self.repo, self.work, self.extractor)["cache_hit"])
            self.assertEqual(runner.call_count, 3)


if __name__ == "__main__":
    unittest.main()
