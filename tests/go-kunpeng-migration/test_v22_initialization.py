"""Source initialization and public consumption occur in different stack frames."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_first_entry import configure
from plan9_init_edges import analyze, verify_frozen
from plan9_workspace import Workspace, WorkspaceError


class InitializationPlanning(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        for directory in ("sensor", "api", "unrelated"):
            (self.repo / directory).mkdir(parents=True)
        (self.repo / "go.mod").write_text("module example.invalid/lifetest\n\ngo 1.16\n")
        (self.repo / "sensor/probe_amd64.go").write_text("""package machine
func sample() int
var Level = sample()
var Width int
func init() {
    Width = sample()
    Level := 1
    Level = sample()
    _ = Level
}
func Peek() int { return Level }
func Direct() int { return Level + sample() }
func Shadow(Level int) int { return Level }
""")
        (self.repo / "sensor/probe_amd64.s").write_text("// source body\n")
        (self.repo / "sensor/probe_arm64.go").write_text("package machine\nvar Level = 0\n")
        (self.repo / "unrelated/data.go").write_text("package spare\nvar Level int\n")
        (self.repo / "api/route.go").write_text("""package api
import "example.invalid/lifetest/sensor"
import alias "example.invalid/lifetest/unrelated"
func Ready() bool { return machine.Level > 0 }
func Other() int { return alias.Level }
func Shadow(machine struct{Level int}) int { return machine.Level }
""")
        (self.repo / "api/alias.go").write_text("""package api
import dev "example.invalid/lifetest/sensor"
func Bits() int { return dev.Width }
""")
        self.ctx = {"go": shutil.which("go"), "goos": "linux", "tags": []}
        self.functions = {
            "source": {"id": "source", "symbol": "·sample(SB)", "goarch": "amd64", "file": "sensor/probe_amd64.s"}
        }
        self.rows = [
            {"entry": "public." + name, "symbol": name, "file": file, "functions": ["source"]}
            for file, names in [
                ("api/route.go", ["Ready", "Other", "Shadow"]),
                ("api/alias.go", ["Bits"]),
                ("sensor/probe_amd64.go", ["Peek", "Direct", "Shadow"]),
            ]
            for name in names
        ]
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.ws = Workspace(root, self.repo)
        self.ws.git("add", ".")
        self.ws.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "source")
        self.base = self.ws.git("rev-parse", "HEAD")

    def test_selected_producers_and_only_cache_readers(self):
        edges, issues = analyze(self.repo, self.functions.values(), self.ctx, self.rows)
        self.assertEqual([r["cache"] for r in edges["source"]], ["Level", "Width"])
        self.assertEqual(
            {(r["consumer"]["symbol"], r["producer"]["cache"]) for r in issues},
            {("Peek", "Level"), ("Bits", "Width"), ("Ready", "Level")},
        )
        functions = [dict(self.functions["source"], goarch="arm64")]
        self.assertEqual(analyze(self.repo, functions, self.ctx, self.rows), ({}, []))

    def test_frozen_source_review_cannot_be_erased_by_stale_or_forged_handoff(self):
        effects, _ = analyze(self.repo, self.functions.values(), self.ctx)
        tasks = {"startup": {"id": "startup", "functions": ["source"], "business_entries": self.rows}}

        def verify(known, **options):
            return verify_frozen(self.ws, self.base, self.functions, self.ctx, tasks, known, **options)

        self.assertEqual({x["task_id"] for x in verify(effects)}, {"startup"})
        (self.repo / "api/route.go").write_text("package api\n")
        self.assertIn("public.Ready", [r["entry"] for r in verify(effects)])
        with self.assertRaisesRegex(WorkspaceError, "differ from the selected source"):
            verify({})
        with self.assertRaisesRegex(WorkspaceError, "Refresh Stage 2"):
            verify({}, require_match=False)

    def test_same_named_unselected_text_does_not_replace_source_identity(self):
        (self.repo / "sensor/ignored_amd64.s").write_text("//go:build optin\n// +build optin\n\n")
        extra = dict(self.functions["source"], file="sensor/ignored_amd64.s", id="excluded")
        found, _ = analyze(self.repo, [*self.functions.values(), extra], self.ctx, self.rows)
        self.assertEqual(list(found), ["source"])

    def test_public_first_entry_cannot_claim_both_events(self):
        _, reviews = analyze(self.repo, self.functions.values(), self.ctx, self.rows)
        row = self.rows[0]
        trial = {
            **{k: row[k] for k in ("file", "symbol")},
            "implementation": {"file": "sensor/impl.s", "symbol": "candidate"},
            "test": "TestServe",
            "overlays": [],
        }
        task = {"id": "startup", "functions": ["source"], "business_entries": [row]}
        resource = {
            "task_id": "startup",
            "functions": [{"id": "source"}],
            "inputs": [],
            "write_paths": ["sensor/impl.s"],
            "differential_tests": ["TestServe"],
        }
        with self.assertRaisesRegex(WorkspaceError, "same-stack first entry"):
            configure(
                self.ws, {"tasks": [task], "business_entry_review": reviews}, resource, {"first_entry": trial}
            )

    def test_scalar_lifecycle_route_cannot_sign_vector_or_loop_and_requires_frozen_cell(self):
        from plan9_scalar_lifecycle import binding, scalar_leaf

        _, reviews = analyze(self.repo, self.functions.values(), self.ctx, self.rows)
        first = self.rows[0]
        plan = {
            "functions": list(self.functions.values()),
            "runtime_context": {"sha256": "test"},
            "business_entry_review": reviews,
        }
        self.assertEqual(binding(plan, "source", first)["producer"]["cache"], "Level")
        for extra in ({"sve_regions": [{}]}, {"loop_candidates": [{}]}):
            with self.assertRaisesRegex(WorkspaceError, "without vector or loop"):
                binding({**plan, "functions": [dict(plan["functions"][0], **extra)]}, "source", first)
        with self.assertRaisesRegex(WorkspaceError, "without vector or loop"):
            binding(plan, "source", first, regional=True)
        scalar_leaf([{"word": "f90007e0", "pc": 8}, {"word": "d65f03c0", "pc": 12}])
        for word in ["04a03000", "94000000", "d63f0000", "1400000f"]:
            with self.assertRaises(WorkspaceError):
                scalar_leaf([{"word": word, "pc": 8}])
