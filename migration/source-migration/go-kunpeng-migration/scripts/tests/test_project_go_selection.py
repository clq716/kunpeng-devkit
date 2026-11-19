"""The project Go choice is automatic until there is no compatible installed SDK."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "environment-prepare/scripts"))
import select_project_go as selector


class ProjectGoSelectionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.mod = self.directory / "go.mod"
        self.work = self.directory / "go.work"

    def select(self, body, versions, *, reject=None, work=None):
        self.mod.write_text("module sample\n" + body)
        if work is not None:
            self.work.write_text(work)
        candidates = []
        for version in versions:
            sdk = self.directory / version / "bin/go"
            sdk.parent.mkdir(parents=True, exist_ok=True)
            sdk.touch()
            candidates.append(sdk)

        def query(path, *args):
            version = path.parents[1].name
            if args == ("version",):
                return "go version go" + version + " linux/arm64"
            if args == ("env", "GOROOT"):
                return str(path.parents[1])
            if version == reject:
                raise ValueError("installed SDK cannot parse module or run its tool")
            if args[:2] == ("work", "edit"):
                return json.dumps({"Use": [{"DiskPath": "."}], "Go": selector.declarations(self.work)[0]["go"]})
            if args[:2] == ("mod", "edit"):
                return json.dumps({"Module": {"Path": "sample"}, "Go": selector.declarations(self.mod)[0].get("go")})
            return ""

        with patch.object(selector, "query", side_effect=query):
            return selector.select(self.mod, self.work if work is not None else None, candidates)

    def test_exact_patch_precedes_newer_tools_and_toolchain_suggestion(self):
        row = self.select("go 1.25.3\ntoolchain go1.26.0", ["1.26.0", "1.25.3", "1.25.4"])
        self.assertEqual(row["reason"], "module_version")
        self.assertIn("go1.25.3 ", row["version"])

    def test_series_prefers_highest_available_patch_before_next_release(self):
        row = self.select("go 1.16", ["1.26.4", "1.16.2", "1.16.15"])
        self.assertIn("go1.16.15 ", row["version"])
        self.assertEqual(row["reason"], "module_version")

    def test_compatible_newer_needed_if_exact_missing_or_unusable(self):
        for versions in (["1.20.6", "1.18.1", "1.19.8"], ["1.19.4", "1.19.8", "1.20.6"]):
            with self.subTest(versions=versions):
                row = self.select("go 1.19.4", versions, reject="1.19.4")
                self.assertEqual(row["reason"], "compatible_newer")
                self.assertIn("go1.19.8 ", row["version"])

    def test_active_workspace_and_missing_go_directive(self):
        row = self.select("go 1.16", ["1.16.15", "1.23.3"], work="go 1.23.2\nuse .")
        self.assertEqual(row["reason"], "compatible_newer")
        row = self.select("toolchain go1.23.4", ["1.23.3", "1.23.4"])
        self.assertIn("go1.23.4 ", row["version"])
        row = self.select("require (\n go v1.2.3\n)", ["1.23.3", "1.24.2"])
        self.assertEqual(row["reason"], "system")
        self.assertIn("go1.23.3 ", row["version"])

    def test_invalid_config_and_workspace_conflict_do_not_request_a_download(self):
        conflict = self.select("go 1.24.2", ["1.26.3"], work="go 1.21\nuse .")
        self.assertEqual(conflict["status"], "check_configuration")
        for work in ("go 1.26\nuse .", "use ."):
            conflict = self.select("go 1.26.0", [], work=work)
            self.assertEqual(conflict["status"], "check_configuration")
        if shutil.which("go"):
            self.mod.write_text("module example.org/bad\ngo 1.16\nunknown_typo bad\n")
            go = Path(shutil.which("go")).resolve()
            result = selector.select(self.mod, None, [go])
            self.assertEqual(result["status"], "check_configuration")
            self.assertIn("unknown_typo", result["reason"])
            result = selector.select(None, None, [go])
            self.assertEqual((result["status"], result["reason"]), ("selected", "system"))

    def test_none_or_too_old_requires_download_confirmation(self):
        for versions in ([], ["1.18.8", "1.23rc1"]):
            row = self.select("go 1.23.2", versions)
            self.assertEqual(row["status"], "download_required")
            self.assertIsNone(row["project_go"])

    @unittest.skipUnless(shutil.which("go"), "requires an installed Go")
    def test_workspace_cli_discovers_validates_and_can_be_disabled(self):
        sdk = Path(shutil.which("go")).resolve()
        app = self.directory / "app"
        lib = self.directory / "library with spaces"
        app.mkdir()
        lib.mkdir()
        for folder, name in [(app, "app"), (lib, "lib")]:
            (folder / "go.mod").write_text(f"module example.org/{name}\n\ngo 1.20\n")
        self.work.write_text('go 1.21\nuse (\n ./app\n "./library with spaces" // secondary module\n)\n')

        def run(root, setting="auto", *args):
            output = io.StringIO()
            argv = ["select_project_go.py", "--project-root", str(root), *args]
            with patch.object(sys, "argv", argv), patch.object(selector, "installed", return_value=[sdk]), \
                    patch.dict(os.environ, {"GOWORK": setting}), redirect_stdout(output):
                selector.main()
            return json.loads(output.getvalue())

        old = {p: p.read_bytes() for p in (self.work, app / "go.mod", lib / "go.mod")}
        for root in (self.directory, app):
            row = run(root)
            self.assertEqual(row["status"], "selected", row)
            self.assertEqual(row["workspace"], str(self.work))
            self.assertEqual(row["modules"], list(map(str, (app / "go.mod", lib / "go.mod"))))
        self.assertIsNone(run(app, "off")["workspace"])
        self.assertEqual(run(app, "off", "--go-work", str(self.work))["workspace"], str(self.work))
        self.assertIsNone(run(app, str(self.work), "--go-work", "off")["workspace"])
        self.assertEqual({p: p.read_bytes() for p in old}, old)

        self.work.write_text("go 1.21\nuse ./app\n")
        self.assertEqual(run(lib)["status"], "check_configuration")
        (app / "go.mod").write_text("go 1.20\n")
        self.assertEqual(run(self.directory)["status"], "check_configuration")
        self.assertEqual(run(app, "off")["status"], "check_configuration")

    @unittest.skipUnless(shutil.which("go"), "requires an installed Go")
    def test_real_go_selection_is_offline_and_leaves_project_unchanged(self):
        go = Path(shutil.which("go")).resolve()
        self.mod.write_text("module example.org/test\n\ngo 1.16\n")
        before = self.mod.read_bytes()
        with patch.dict(os.environ, {"GOTOOLCHAIN": "go1.99.9+auto", "GOROOT": "/nonexistent"}):
            result = selector.select(self.mod, None, [go])
        self.assertEqual(result["status"], "selected", result)
        self.assertEqual(result["project_go"], str(go))
        self.assertEqual(self.mod.read_bytes(), before)
        self.assertEqual(list(self.directory.iterdir()), [self.mod])


if __name__ == "__main__":
    unittest.main()
