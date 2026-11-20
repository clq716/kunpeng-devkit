"""Reachability is a statement about the complete selected source build, not a sampled executable."""

from pathlib import Path
import shutil
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_private_text import inspect
from plan9_tasks import text_exclusions
from plan9_workspace import WorkspaceError


class PackagePrivateText(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = {
            "go": shutil.which("go"),
            "goos": "linux",
            "tags": [],
            "env": {"CGO_ENABLED": "0"},
        }
        (self.root / "go.mod").write_text("module example.invalid/closed\n\ngo 1.16\n")
        names = [
            "noCall",
            "direct",
            "stored",
            "foreign",
            "otherBuild",
            "viaAsm",
            "withVector",
        ]
        (self.root / "stub_amd64.go").write_text(
            "package library\n"
            + "".join(f"func {n}() int\n" for n in names)
            + "func Use() int{return direct()}\nvar Fn=stored\n"
        )
        (self.root / "tag.go").write_text(
            '//go:build optin\n// +build optin\n\npackage library\nimport _ "unsafe"\n'
            + "//go:linkname aliased example.invalid/closed.foreign\nfunc aliased() int\nfunc Extra() int{return otherBuild()}\n"
        )
        (self.root / "impl_amd64.s").write_text(
            '#include "textflag.h"\n'
            + "".join(
                f"TEXT ·{n}(SB), NOSPLIT, $0-8\n\tMOVQ $1, ret+0(FP)\n\tRET\n"
                for n in names
            )
            + "TEXT ·bridge(SB), NOSPLIT, $0-0\n\tJMP ·viaAsm(SB)\n"
        )
        self.funcs = [
            {"goarch": "amd64", "file": "impl_amd64.s", "symbol": n, "id": "owner-" + n}
            for n in names
        ]
        self.funcs[-1]["sve_regions"] = [{"region": "already detected"}]

    def test_one_private_entry_and_no_loss_of_function_values_or_prior_vector_opportunities(
        self,
    ):
        result = inspect(self.root, self.funcs, self.ctx)
        self.assertEqual(result["status"], "checked", result.get("reason"))
        self.assertEqual(set(result["functions"]), {"owner-noCall"})
        self.assertIn("example.invalid/closed", result["profiles"][0]["packages"])
        row = result["functions"]["owner-noCall"]
        self.assertEqual(
            {r["file"] for r in row["sources"]}, {"stub_amd64.go", "impl_amd64.s"}
        )
        opts = {"freeze": True, "private": result["functions"]}
        read = lambda f: (self.root / f).read_bytes()
        members = {f["id"]: f for f in self.funcs}
        self.assertIn(
            "owner-noCall", text_exclusions([row], members, [], self.ctx, read, **opts)
        )
        with self.assertRaisesRegex(WorkspaceError, "Rebuild"):
            text_exclusions(
                [dict(row, sources=row["sources"][:1])],
                members,
                [],
                self.ctx,
                read,
                **opts,
            )
        with self.assertRaisesRegex(WorkspaceError, "SVE regions"):
            text_exclusions(
                [row],
                {
                    **members,
                    "owner-noCall": dict(members["owner-noCall"], sve_regions=[{}]),
                },
                [],
                self.ctx,
                read,
                **opts,
            )

    def test_unknown_foreign_input_and_failed_compilation_keep_the_source(self):
        (self.root / "extra.syso").write_bytes(b"unrecognized opaque compiled data")
        result = inspect(self.root, self.funcs, self.ctx)
        self.assertEqual(result["functions"], {})
        self.assertEqual(result["status"], "unproven")

    def test_default_handoff_never_builds_and_explicit_artifacts_are_read_only(self):
        import json
        from unittest.mock import patch
        from plan9_private_text import capture, consume
        from plan9_tasks import create_handoff
        from plan9_workspace import read_json

        self.ctx.update(goarches=["amd64", "arm64"], evidence="fixture source build")
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            hints = work / "hints.json"
            source = [dict(f, evidence="source TEXT") for f in self.funcs[:2]]
            configuration = {
                "build_context": self.ctx,
                "runtime_context": {"bound": True},
                "manual_functions": source,
                "cfg_gap": "independent scope test",
            }
            hints.write_text(json.dumps(configuration))
            with (
                patch(
                    "plan9_tasks.measured_context",
                    return_value=({"bound": True}, self.ctx),
                ),
                patch(
                    "plan9_private_text.investigate",
                    side_effect=AssertionError(
                        "ordinary Stage 2 attempted a project build"
                    ),
                ),
            ):
                create_handoff(work, self.root, None, hints.name, "normal.json")
            normal = read_json(work / "normal.json")
            self.assertEqual(normal["unreachable_texts"], [])
            receipt = capture(
                work,
                self.root,
                work / "normal.json",
                "reports/plan9-private-text/explicit",
            )
            self.assertTrue(read_json(work / receipt["path"])["profiles"])
            with (
                patch(
                    "plan9_private_text.run",
                    side_effect=AssertionError("static import called the Go tool"),
                ),
                patch(
                    "plan9_private_text.investigate",
                    side_effect=AssertionError("static import built the project"),
                ),
            ):
                proof = consume(work, self.root, self.funcs, self.ctx, receipt)
                self.assertEqual(set(proof), {"owner-noCall"})
                original = (work / receipt["path"]).read_bytes()
                relabeled = read_json(work / receipt["path"])
                substitute = dict(self.funcs[0], file="other/impl_amd64.s")
                relabeled["inventory"][0]["file"] = substitute["file"]
                relabeled["functions"]["owner-noCall"]["sources"][0]["file"] = (
                    substitute["file"]
                )
                (work / receipt["path"]).write_text(json.dumps(relabeled))
                from plan9_workspace import sha256_file

                with self.assertRaisesRegex(
                    WorkspaceError, "frozen source declaration"
                ):
                    consume(
                        work,
                        self.root,
                        [substitute],
                        self.ctx,
                        dict(receipt, sha256=sha256_file(work / receipt["path"])),
                    )
                (work / receipt["path"]).write_bytes(original)
                new = [
                    dict(
                        self.funcs[0], sve_regions=[{"region_id": "already-nominated"}]
                    )
                ]
                self.assertEqual(consume(work, self.root, new, self.ctx, receipt), {})
                (self.root / "more.go").write_text(
                    "package library\nvar callback=noCall\n"
                )
                with self.assertRaisesRegex(WorkspaceError, "different source tree"):
                    consume(work, self.root, self.funcs, self.ctx, receipt)
                (self.root / "more.go").unlink()
                (
                    work / "reports/plan9-private-text/explicit/amd64-after.nm.gz"
                ).write_bytes(b"changed")
                with self.assertRaisesRegex(WorkspaceError, "missing or changed"):
                    consume(work, self.root, self.funcs, self.ctx, receipt)
