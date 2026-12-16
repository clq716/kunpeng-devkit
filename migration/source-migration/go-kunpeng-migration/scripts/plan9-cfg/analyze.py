#!/usr/bin/env python3
"""独立分析 Go Plan 9 amd64 函数，或从阶段 4 CPG 提取语义、资产绑定及剩余区域。"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import brief
import cpg
import prepare
import run
from analysis_report import export


def _discover(project):
    """默认只选择包含 amd64 文件名分量的汇编，通用文件用 --amd64 显式补选。"""
    for directory, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and d not in ("vendor", "testdata"))
        for name in sorted(files):
            if name.endswith(".s") and "amd64" in name[:-2].split("_") and not name.startswith((".", "_")):
                yield (Path(directory) / name).relative_to(project)


def _extract(args):
    project = args.project_root
    if not args.amd64:
        args.amd64 = list(_discover(project))
    if not args.amd64:
        raise ValueError("no amd64 assembly found; select a .s file with --amd64")
    # 参数检查优先于构建，复用与阶段 4 相同的 Go 前端和文件校验。
    run.selected_files(project, args)
    built = prepare.prepare(project, args.work_dir, args.build_go)
    args.extractor = Path(built["binary"])
    if not args.go_version:
        args.go_version = built.get("go_version") or subprocess.run(
            [args.build_go or "go", "env", "GOVERSION"], cwd=args.work_dir,
            env={**os.environ, "GOTOOLCHAIN": "local", "GOWORK": "off"},
            check=True, capture_output=True, text=True, timeout=60,
        ).stdout.strip()
    return run.run(args, graph_only=True)


def _read_cpg(args):
    graph = json.loads(args.cpg.read_text(encoding="utf-8"))
    if graph.get("schema_version") != 1 or not all(
        isinstance(graph.get(key), list) for key in ("functions", "go_hosts", "edges")
    ):
        raise ValueError("expected a plan9-cfg cpg.json with typed instructions")
    project = args.project_root
    if project:
        for field in ("source_sha256", "go_source_sha256"):
            paths = {("source", name): project / name for name in graph[field]}
            if any(".." in path.parts for path in paths.values()) or run.digest_inputs(paths) != graph[field]:
                raise ValueError(f"{field} changed; extract the CPG again")
    # 历史图缺少操作数角色。按当前指令表从原有带类型 AST 重新建边，不能套用旧到达定义。
    hosts = {
        "functions": graph["go_hosts"], "source_sha256": graph["go_source_sha256"],
        "diagnostics": graph.get("host_diagnostics", []),
        "inactive_assembly": [fn["id"] for fn in graph["functions"] if fn.get("build_active") is False],
        "package_function_value_uses": graph.get("package_function_value_uses", []),
    }
    graph.pop("edges")
    graph.pop("nodes", None)
    graph["go_host_facts"] = hosts
    return cpg.build_cpg(graph)


def analyze(args):
    work = run.absolute_directory(args.work_dir.absolute(), "--work-dir", False)
    args.work_dir = work
    if args.project_root:
        project = run.absolute_directory(args.project_root.absolute(), "--project-root", True)
        args.project_root = project
    elif args.cpg:
        project = None
    else:
        raise ValueError("provide --project-root or --cpg")
    if args.cpg and args.amd64:
        raise ValueError("--amd64 selects source files; cannot combine it with --cpg")
    tag = run._validate_tag(args.tag)
    dest = work / "analysis" / (tag or "")
    run.reject_symlinks(dest)
    if project and (work.is_relative_to(project) or prepare.overlaps(project, dest)):
        raise ValueError("analysis output must be outside the project")
    graph = _read_cpg(args) if args.cpg else _extract(args)
    active = [fn for fn in graph["functions"] if fn["goarch"] == "amd64" and fn["build_active"]]
    if not active:
        raise ValueError(f"no active amd64 function; check tags and inputs: {graph.get('diagnostics', [])[:4]}")
    if args.function:
        selected = brief._resolve_function({"functions": active}, args.function)
        graph["functions"] = [selected]
    _, index = export(graph, project, dest, brief.build_briefs, brief.render_markdown)
    return {"status": index["status"], "function_count": index["function_count"],
            "index": str(dest / "index.json"), "briefs": str(dest / "briefs.md")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, help="Go 项目目录，默认递归发现文件名含 amd64 分量的 .s")
    parser.add_argument("--amd64", type=Path, action="append", default=[], help="显式选择 .s，可重复，路径相对项目根")
    parser.add_argument("--cpg", type=Path, help="从已有 cpg.json 重放，省略 --project-root 时无需源码和 Go")
    parser.add_argument("--work-dir", type=Path, required=True, help="项目外的工作目录")
    parser.add_argument("--function", help="仅输出一个生效的函数名或完整 ID，重名时报错并列出 ID")
    parser.add_argument("--tag", help="隔离输出到 analysis/<tag>/")
    parser.add_argument("--build-go", help="离线构建提取器的 Go >= 1.23")
    parser.add_argument("--go-version", help="源码构建约束使用的版本，如 go1.23")
    parser.add_argument("--tags", default="", help="逗号分隔的项目构建标签")
    parser.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--cgo", action="store_true")
    parser.set_defaults(arm64=[], module=None, revision=None)
    args = parser.parse_args()
    try:
        result = analyze(args)
    except brief.QueryError as exc:
        result = exc.document()
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result = {"error": {"message": str(exc)}}
    print(json.dumps(result, ensure_ascii=False))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
