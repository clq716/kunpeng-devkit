"""Exercise the gap between an instrumented candidate and an ordinary public program."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))

from plan9_public_dispatch import public_stack, require
from plan9_workspace import WorkspaceError


class Production(unittest.TestCase):
    def test_live_route_must_include_public_entry_and_application(self):
        request = {"entry":"example.org/a.Writer.Write", "site":{"symbol":"example.org/a.kernel.abi0"}}
        frames = ["example.org/a.kernel","example.org/a.writeLoop","example.org/a.Writer.Write","main.main"]
        self.assertTrue(public_stack(frames,request))
        self.assertFalse(public_stack(frames[:-2]+["main.main"], request))
        self.assertFalse(public_stack(frames[:-1]+["testing.tRunner","main.main"],request))
        self.assertFalse(public_stack(["example.org/a.Writer.Write",*frames[:1],"main.main"],request))
        self.assertFalse(public_stack(frames[:-1]+["example.org/a.TestWriter"],request))

    def test_selected_and_promoted_require_public_coverage(self):
        plan={"functions":[{"id":"region"}]}
        with patch("plan9_public_dispatch.entry_targets",return_value=[({"file":"w.go","symbol":"W.Write"},{})]):
            for missing in (None, [], {}):
                with self.subTest(value=missing), self.assertRaisesRegex(WorkspaceError,"production_dispatch|no-overlay"):
                    require(None,missing,{},"the-final-tree",plan)

    @unittest.skipUnless(shutil.which("go"), "Go source checker needs the same standard parser as production")
    def test_hook_type_assertion_and_env_change_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            checker=out/"checker"
            subprocess.run(["go","build","-o",checker,SCRIPTS/"plan9-public-caller/main.go"],check=True)
            for code, ok in [
                ('import "fmt"\nfunc main(){fmt.Println("public")}',True),
                ('func main(){var w interface{}; if x,ok:=w.(interface{ BindForTest() });ok{x.BindForTest()}}',False),
                ('import e "os"\nfunc main(){e.Setenv("ROUTE","candidate")}',False),
                ('import x "reflect"\nfunc main(){_=x.TypeOf(1)}',False),
            ]:
                f=out/"main.go";f.write_text("package main\n"+code)
                proc=subprocess.run([checker,f],capture_output=True)
                self.assertEqual(proc.returncode==0,ok,proc.stderr)

    @unittest.skipUnless(sys.platform == "linux" and platform.machine() == "aarch64",
                         "runs the ordinary client on a native ARM64 kernel")
    def test_no_overlay_ordinary_program_crosses_the_selected_assembly(self):
        from plan9_public_dispatch import measure
        from plan9_workspace import Workspace, ref, sha256_file, write_json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", repo], check=True)
            ws = Workspace(root, repo)
            (repo / "go.mod").write_text("module example.org/plain\n\ngo 1.16\n")
            (repo / "route.go").write_text("package plain\nfunc Transform(x byte) byte {return x+1}\n")
            ws.git("add", ".")
            ws.git("-c", "user.name=fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "base")
            base = ws.git("rev-parse", "HEAD")
            (repo / "rare_arm64.s").write_text('#include "textflag.h"\nTEXT ·rare(SB),NOSPLIT,$0-9\n'
                                             '    MOVBU x+0(FP), R0\n    ADD $1, R0\n    MOVB R0, ret+8(FP)\n    RET\n')
            (repo / "route.go").write_text("package plain\nfunc rare(x byte) byte\nvar hooked bool\n"
                "func EnableHook(){hooked=true}\n//go:noinline\nfunc Transform(x byte) byte {"
                "if hooked{return rare(x)};return x+1}\n")
            ws.git("add", ".")
            hook_only = ws.index_tree(repo)
            (repo / "route.go").write_text("package plain\nfunc rare(x byte) byte\n"
                                         "//go:noinline\nfunc Transform(x byte) byte {return rare(x)}\n")
            ws.git("add", ".")
            production = ws.index_tree(repo)
            (root / "main.go").write_text('package main\nimport ("os"; p "example.org/plain")\n'
                'func main(){b,e:=os.ReadFile(os.Args[1]);if e!=nil{panic(e)};'
                'b[0]=p.Transform(b[0]);if e=os.WriteFile(os.Args[2],b,0600);e!=nil{panic(e)}}\n')
            (root / "input.bin").write_bytes(b"A")
            (root / "expected.bin").write_bytes(b"B")
            go = Path(shutil.which("go")).resolve()
            entry = {"file":"route.go","symbol":"Transform"}
            write_json(root/"task.json",{"build_context":{"goos":"linux","env":{"CGO_ENABLED":"0"},"tags":[]}})
            plan = {"go":str(go),"base_commit":base,"task_plan":ref(ws,"task.json"),
                    "toolchain":{"binary_sha256":sha256_file(go),"target":"linux/arm64"},
                    "inputs":[ref(ws,"input.bin")],"functions":[{"id":"r"}],
                    "first_entry":{**entry,"implementation":{"file":"rare_arm64.s","symbol":"·rare"}}}
            write_json(root/"plan.json",plan)
            spec = {"resource_plan":ref(ws,"plan.json"),"entry":entry,"function_id":"r","caller":ref(ws,"main.go"),
                    "input":ref(ws,"input.bin"),"expected":ref(ws,"expected.bin"),"env":{}}
            write_json(root/"active.json",{**spec,"result_tree":production})
            proof=measure(ws,"active.json","measured")
            require(ws,[proof],spec["resource_plan"],production,plan)
            with self.assertRaisesRegex(WorkspaceError,"another plan, tree"):
                require(ws,[proof],spec["resource_plan"],hook_only,plan)
            write_json(root/"old.json",{**spec,"result_tree":hook_only})
            with self.assertRaisesRegex(WorkspaceError,"linked instruction|command failed"):
                measure(ws,"old.json","failed")
