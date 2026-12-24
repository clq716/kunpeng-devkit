#!/usr/bin/env python3
"""检查 Go 迁移 Skill 的开发文档，并按当前代码生成《现状》。

用法（在仓库任意目录执行，只用标准库）：
  doc_check.py check [--strict]   查失效链接、文档头、入口可达性、过期的《现状》，并列出待复核的文档
  doc_check.py status [--write]   输出或写入《现状》
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import unquote

DOCS = Path(__file__).resolve().parents[1]
ROOT = DOCS.parents[2]
SKILL = ROOT / "migration/source-migration/go-kunpeng-migration"
ENTRY, STATUS, ARCHIVE = DOCS / "README.md", DOCS / "现状.md", DOCS / "archive"
GENERATED = {DOCS / "资产沉淀报告.md"}  # 由收割工具生成，没有文档头
STATES = ("current", "plan", "report", "archived")
LINK = re.compile(r"\]\(<?([^()<>\n]*(?:\([^()]*\)[^()<>\n]*)?)>?\)")


def run(*command: str) -> str:
    return subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8").stdout


def header(path: Path) -> Dict[str, Any]:
    """读文档头。只支持本仓约定的写法：标量、行内空列表和缩进列表。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return {}
    result: Dict[str, Any] = {}
    key = ""
    for line in lines[1:lines.index("---", 1)]:
        if line.startswith("  - ") and key:
            result[key] = [*(result[key] or []), line[4:].strip()]
        elif ":" in line:
            key, _, value = line.partition(":")
            result[key] = [] if value.strip() == "[]" else value.strip()
    return result


def links(path: Path) -> List[Tuple[str, Path]]:
    """返回文档里的本地链接与目标，跳过代码块。"""
    text = re.sub(r"^\s*```.*?^\s*```", "", path.read_text(encoding="utf-8"), flags=re.S | re.M)
    found = []
    for url in LINK.findall(text):
        target = unquote(url.partition("#")[0]).strip()
        if target and not re.match(r"[a-z]{2,}:", target):
            found.append((url, Path(os.path.normpath(path.parent / target))))
    return found


def covered(name: str) -> Path:
    """`covers` 的路径相对 Skill 目录，以 `tools/` 开头的相对仓库根。"""
    return (ROOT if name.startswith("tools/") else SKILL) / name


def subcommands(script: str) -> List[str]:
    text = run(sys.executable, "-B", str(SKILL / "scripts" / script), "--help")
    match = re.search(r"\{([a-z0-9_,-]+)\}\s*\.\.\.", text)
    return match.group(1).split(",") if match else []


def constant(script: str, name: str) -> Any:
    for node in ast.parse((SKILL / "scripts" / script).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            return ast.literal_eval(node.value)
    raise SystemExit(f"{script} 里没有常量 {name}")


def line_count(paths: List[Path]) -> str:
    return f"{len(paths)} 个，{sum(len(path.read_bytes().splitlines()) for path in paths):,} 行"


def render_status() -> str:
    scripts, analysis = SKILL / "scripts", SKILL / "scripts/plan9-analysis"
    registry = json.loads(run(sys.executable, "-B", str(scripts / "asset_registry.py"), "validate", "--json"))["stats"]
    rules = SKILL / "assets/plan9-analysis"
    rows = [
        ("指令映射", f"{registry['isa_mapping_rows']} 行"),
        ("原语头文件", registry["primitives"]),
        ("ABI 结构模板", registry["abi_patterns"]),
        ("算子契约", f"{registry['operators_total']}，已实现 {registry['operators_implemented']}，待补 {registry['operators_backlog']}"),
        ("C 内核", f"{registry['kernels']}，直出层 {registry['kernels_fast_path']}，参考层 {registry['kernels_reference_only']}"),
        ("循环骨架", registry["skeletons"]),
        ("调优手册", registry["playbooks"]),
        ("静态分析规则：局部行为", len(list((rules / "behaviors").glob("*.json")))),
        ("静态分析规则：组合关系", len(list((rules / "patterns").glob("*.json")))),
        ("静态分析规则：识别", len(list((rules / "recognition").glob("*.json")))),
        ("Plan 9 参考文档", f"{len(list((SKILL / 'source-migration-scan/references/plan9').glob('*.md')))} 篇"),
        ("Skill 文档", f"{len(list(SKILL.rglob('*.md')))} 篇"),
        ("顶层脚本 `scripts/*.py`", line_count(sorted(scripts.glob("*.py")))),
        ("分析器 Python", line_count(sorted(analysis.rglob("*.py")))),
        ("分析器 Go，不含 vendor", line_count(sorted((analysis / "plan9-cfg").glob("*.go")))),
    ]
    entries = ["state_manager.py", "go_verify_gate.py", "plan9_deliver.py", "plan9_plan.py", "plan9_adopt.py", "go_oracle.py",
               "plan9_verify_entries.py", "asset_registry.py", "migration_workspace.py", "asm2arm_build.py", "tool_registry.py"]
    steps = constant("plan9_deliver.py", "STEPS")
    facts = [
        ("单包交付步骤", "、".join(f"`{step}`" for step in steps)),
        ("差分预言机", "、".join(f"`{tier}`" for tier in constant("go_oracle.py", "TIERS"))),
        ("差分失败上限", f"{constant('go_oracle.py', 'DEFAULT_MAX_ATTEMPTS')} 次"),
        ("短输入实测长度", "、".join(map(str, constant("go_oracle.py", "CUTOFF_LENGTHS")))),
        ("试跑计时长度", "、".join(map(str, constant("plan9_adopt.py", "TIMING_LENGTHS")))),
        ("试跑默认特性", f"`{constant('plan9_adopt.py', 'DEFAULT_MARCH')}`"),
    ]
    out = ["---", "status: current", "covers: []", "verified: generated", "---", "# 现状", "",
           "由 `tools/doc_check.py status --write` 按当前代码生成，不要手改。其他文档需要这些数字时链接到这里。", "",
           "## 1. 规模", "", "| 项目 | 当前值 |", "| :--- | :--- |", *(f"| {name} | {value} |" for name, value in rows), "",
           "## 2. 流程常数", "", "| 项目 | 当前值 |", "| :--- | :--- |", *(f"| {name} | {value} |" for name, value in facts), "",
           "## 3. 子命令", "", "| 脚本 | 子命令 |", "| :--- | :--- |",
           *(f"| `{name}` | {'、'.join(f'`{item}`' for item in subcommands(name)) or '无，直接带参数运行'} |" for name in entries), ""]
    return "\n".join(out)


def check(strict: bool) -> int:
    errors: List[str] = []
    review: List[str] = []
    documents = sorted(DOCS.rglob("*.md"))
    active = [path for path in documents if ARCHIVE not in path.parents]
    name = lambda path: path.relative_to(DOCS).as_posix()

    graph = {path: links(path) for path in documents}
    for path, found in graph.items():
        errors += [f"失效链接：{name(path)} -> {url}" for url, target in found if not target.exists()]

    seen, queue = {ENTRY}, [ENTRY]
    while queue:
        for _, target in graph.get(queue.pop(), []):
            if target in graph and target not in seen and ARCHIVE not in target.parents:
                seen.add(target)
                queue.append(target)
    errors += [f"从入口找不到：{name(path)}" for path in active if path not in seen]

    for path in active:
        if path in GENERATED:
            continue
        head = header(path)
        if head.get("status") not in STATES[:3]:
            errors.append(f"文档头缺少有效的 status：{name(path)}")
            continue
        if head["status"] == "report":
            if not head.get("tested"):
                errors.append(f"报告没有写被测提交 tested：{name(path)}")
            continue
        commit, covers = head.get("verified"), head.get("covers")
        if path == STATUS:
            continue
        if not commit or not isinstance(covers, list):
            errors.append(f"文档头缺少 covers 或 verified：{name(path)}")
            continue
        missing = [item for item in covers if not covered(item).exists()]
        errors += [f"covers 指向不存在的路径：{name(path)} -> {item}" for item in missing]
        if subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=ROOT, capture_output=True).returncode:
            errors.append(f"verified 不是当前分支上的提交：{name(path)} -> {commit}")
        elif covers and not missing and subprocess.run(
                ["git", "diff", "--quiet", commit, "HEAD", "--", *(str(covered(item)) for item in covers)], cwd=ROOT).returncode:
            # 改动后又还原的代码内容没有变化，不需要复核。
            changed = run("git", "log", "--format=%h", f"{commit}..HEAD", "--", *(str(covered(item)) for item in covers)).split()
            if changed:
                review.append(f"{name(path)}：{commit} 之后有 {len(changed)} 个提交改了它描述的代码（{'、'.join(changed[:5])}）")

    if not STATUS.is_file() or STATUS.read_text(encoding="utf-8") != render_status():
        errors.append("《现状》与代码不一致，运行 doc_check.py status --write")

    for title, items in (("错误", errors), ("待复核", review)):
        print(f"{title}：{len(items)}")
        for item in items:
            print(f"- {item}")
    return 1 if errors or (strict and review) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check").add_argument("--strict", action="store_true", help="有待复核的文档时也返回 1")
    sub.add_parser("status").add_argument("--write", action="store_true", help="写入 现状.md")
    args = parser.parse_args()
    if args.command == "check":
        return check(args.strict)
    text = render_status()
    if args.write:
        STATUS.write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
