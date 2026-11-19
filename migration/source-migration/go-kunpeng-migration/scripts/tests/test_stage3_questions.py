"""Exercise the question boundary, including real selector subprocesses and historical Markdown."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from stage3_questions import pending_items, resolve

OLD = """# Stage 2
```yaml
- id: dep_assembly_scope
  category: 依赖分析
  question: "哪些可达的 TEXT 函数需要迁移，还是保留 Go 回退？"
  options:
    - id: partial
      label: 只迁移部分函数
- id: dep_encoding_choice
  category: 汇编
  question: "Go 汇编器不支持 SVE 助记符时是否授权使用 WORD？"
  options:
    - id: choose
      label: 等待批准
- id: dep_api
  category: 接口
  question: "公开 API 返回值是否需要兼容旧客户端？"
  options:
    - id: keep
      label: "保留返回值"
  context: "背景中存在 WORD、SVE、TEXT、多个 Go 版本。"
- id: dep_llvm
  category: Native 环境
  question: "是否授权在工作目录下载 LLVM？"
  options:
    - id: local
      label: 使用已安装工具
```
"""
OLD_GO = """```yaml
- id: env_project_go
  category: 工具链
  question: "README 与 go.mod 不同，应该选择哪个 Go？"
  options:
    - id: system
      label: 系统工具链
```
"""


class Stage3Questions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "project"
        self.reports = root / "work/reports"
        self.project.mkdir()
        self.reports.mkdir(parents=True)
        self.stage1 = self.reports / "stage_1_pending_items.md"
        self.stage2 = self.reports / "stage_2_pending_items.md"
        self.stage1.write_text(OLD_GO)
        self.stage2.write_text(OLD)

    def run_stage3(self, directive, extra=()):
        (self.project / "go.mod").write_text(f"module example.test/project\n\ngo {directive}\n")
        result = subprocess.run([sys.executable, "-B", SCRIPTS / "stage3_questions.py", "--work-dir",
                                 self.reports.parent, "--project-root", self.project, *extra], text=True, capture_output=True)
        self.assertTrue(result.stdout, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, json.loads((self.reports / "stage_3_questions.json").read_text()))
        return result.returncode, report

    def test_old_questions_new_selector_and_untouched_permissions(self):
        # A tiny local SDK exercises the selector's normal process interface on hosts without a project Go.
        sdk = self.project.parent / "fixture-sdk"
        (sdk / "bin").mkdir(parents=True)
        launcher = sdk / "bin/go"
        launcher.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\nimport sys\n"
                            "a=sys.argv[1:]\n"
                            "if a == ['version']: print('go version go1.15.11 linux/amd64')\n"
                            "elif a == ['env','GOROOT']: print(Path(__file__).resolve().parents[1])\n"
                            "elif a[:3] == ['mod','edit','-json']: print('{\"Module\":{\"Path\":\"example.test/project\"},\"Go\":\"1.15\"}')\n"
                            "elif a[0] == 'tool': print('fixture version')\n"
                            "else: sys.exit(1)\n")
        launcher.chmod(0o755)
        code, result = self.run_stage3("1.15", ["--candidate", launcher])
        self.assertEqual((code, result["go"]["status"], result["status"]), (0, "selected", "needs_confirmation"))
        self.assertEqual([q["id"] for q in result["questions"]], ["dep_api", "dep_llvm"])
        originals = pending_items(self.stage2)
        self.assertEqual(result["questions"][0]["options"], originals[2]["options"])
        self.assertEqual({r["rules"][0] for r in result["automatic"]}, {"plan9_text_scope", "project_go", "sve_encoding"})

    def test_only_missing_local_sdk_generates_single_download_choice(self):
        self.stage2.write_text(OLD_GO.replace("env_project_go", "dep_project_go"))
        code, result = self.run_stage3("99.99")
        self.assertEqual(code, 0)
        self.assertEqual(result["go"]["status"], "download_required")
        self.assertEqual([r["id"] for r in result["questions"]], ["env_go_download"])
        self.stage2.write_text("# 无待确认项")
        code, result = self.run_stage3("not-a-go-version")
        self.assertEqual((code, result["status"], result["questions"]), (1, "needs_preparation", []))

    def test_mixed_records_and_unparsed_inputs_do_not_get_forwarded(self):
        mixed = {"id": "dep_encode", "category": "工具", "question": "是否允许使用 SVE WORD 并下载外部编码器？",
                 "options": [{"id": "yes", "label": "同时允许"}]}
        questions, _, issues = resolve([mixed], {"status": "selected"})
        self.assertFalse(questions)
        self.assertEqual(issues[0]["id"], "dep_encode")
        self.stage2.write_text("```yaml\n- id: x\n  broken row\n```")
        code, result = self.run_stage3("99.99")
        self.assertEqual((code, result["status"]), (1, "needs_preparation"))
        self.assertIn("stage_2_pending_items.md", str(result["issues"]))

    def test_duplicate_and_unknown_permissions(self):
        row = {"id": "external_network", "category": "授权", "question": "允许访问私有模块源吗？",
               "options": [{"id": "decline", "label": "保持离线"}]}
        q, _, issues = resolve([row, row], {"status": "selected"})
        self.assertEqual(q, [row])
        self.assertFalse(issues)
        _, _, issues = resolve([row, {**row, "question": "允许推送到源仓库吗？"}], {"status": "selected"})
        self.assertTrue(issues)

    def test_paraphrased_technical_choices_and_wrong_labels_cannot_reach_customer(self):
        for index, text in enumerate(("这些入口要全部翻译，还是只做常用的？", "能否用原始指令字编码缺失的可伸缩向量指令？",
                                      "Which of these functions should be ported?", "May we emit raw instruction words?",
                                      "为了保持公开 API 的返回值，应该把这些入口全部翻译，还是只做常用的？")):
            item = {"id": f"choice_{index}", "category": "用户授权", "question": text,
                    "options": [{"id": "allow", "label": "允许"}]}
            for declared in (item, {**item, "decision": {"action": "public_contract",
                                    "subject": "entry", "evidence": "A proposed code change"}}):
                questions, _, issues = resolve([declared], {"status": "selected"})
                self.assertFalse(questions)
                self.assertTrue(issues)

    def test_new_structured_questions_preserve_real_dependency_and_public_api_decisions(self):
        self.stage2.write_text("""```yaml
- id: lib_revision
  category: 依赖变更
  decision:
    action: dependency_change
    subject: example.org/codec
    evidence: 匹配当前 ABI 的替代分支与原依赖许可不同
  question: 是否将第三方库切换到另一个分支？
  options:
    - id: keep
      label: 保留现有依赖
```""")
        parsed, = pending_items(self.stage2)
        public = {**parsed, "id": "public_api", "decision": {**parsed["decision"], "action": "public_contract",
                  "subject": "Exported.Decode"}, "question": "公开 API 返回值是否必须兼容旧版？"}
        questions, automatic, issues = resolve([parsed, public], {"status": "selected"})
        self.assertEqual(([item["id"] for item in questions], automatic, issues), (["lib_revision", "public_api"], [], []))

    def test_installed_sdk_without_distribution_label_is_not_a_new_authorization(self):
        row = {"id": "env_go_distribution", "category": "环境检测", "question":
               "候选 go1.16.15 的发行方/来源无法从现有安装确认（未验证签名），是否接受该安装作为项目工具链？",
               "options": [{"id": "accept_installed", "label": "接受现有安装"},
                           {"id": "provide_official", "label": "提供官方或指定发行方的同版本 arm64 工具链"}]}
        for identifier in (row["id"], "environment_12"):
            q, automatic, issues = resolve([{**row, "id": identifier}], {"status": "selected"})
            self.assertEqual((q, automatic[0]["rules"], issues), ([], ["project_go"], []))
        restricted = {**row, "question": "用户明确指定发行方和签名，是否允许跳过该要求并使用现有 Go 工具链？"}
        q, automatic, issues = resolve([restricted], {"status": "selected"})
        self.assertEqual((q, automatic), ([], []))
        self.assertTrue(issues)

    def test_publication_error_never_returns_a_customer_question(self):
        (self.reports / "stage_3_questions.json").mkdir()
        (self.project / "go.mod").write_text("module example.test\n\ngo 99.99\n")
        result = subprocess.run([sys.executable, "-B", SCRIPTS / "stage3_questions.py", "--work-dir",
                                 self.reports.parent, "--project-root", self.project], text=True, capture_output=True)
        report = json.loads(result.stdout)
        self.assertEqual((result.returncode, report["status"], report["questions"]), (1, "needs_preparation", []))
        self.assertTrue(report["issues"])


if __name__ == "__main__":
    unittest.main()
