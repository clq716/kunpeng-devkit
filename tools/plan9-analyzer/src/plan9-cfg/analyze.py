#!/usr/bin/env python3
"""独立分析 Go Plan 9 amd64 函数，或从阶段 4 CPG 提取语义、资产绑定及剩余区域。"""

import argparse
import gc
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import analyzer_common
analyzer_common.ensure_import_paths()
import brief
import cpg
import prepare
import run
from analysis_report import Report, export


def _walk_asm_candidates(project):
    """单次遍历 .s 候选，使用与旧清单相同的目录边界。"""
    for directory, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and d not in ("vendor", "testdata"))
        for name in sorted(files):
            if name.endswith(".s") and not name.startswith((".", "_")):
                yield Path(directory) / name


def _discover(project):
    """为冻结清单保留原有文件名候选规则，实时分析使用构建判定。"""
    for path in _walk_asm_candidates(project):
        if analyzer_common.arch_filename_component(path.name, "amd64"):
            yield path.relative_to(project)


def _iter_asm_candidates(project):
    """按构建发现边界迭代普通汇编文件，忽略软链接和特殊文件。"""
    for path in _walk_asm_candidates(project):
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                yield path.relative_to(project)
        except OSError:
            continue


def _list_asm_candidates(project):
    """收集待判定的普通汇编文件，忽略软链接和特殊文件。"""
    return list(_iter_asm_candidates(project))


def _finish_discover(project, args, candidates):
    """按两端生效情况区分迁移目标、可取诊断的未生效文件和未判定文件。"""
    if not candidates:
        return [], [], []
    outcome = prepare.classify_constraints(
        project, args.work_dir, args.build_go, [str(path) for path in candidates],
        tags=args.tags, go_version=args.go_version or "",
        amd64_level=args.amd64_level, cgo=args.cgo,
    )
    args.constraint_context = dict(outcome["context"], classified=True)
    active = outcome["active"]
    reasons = outcome["reasons"]
    admitted, unresolved, inactive = [], [], []
    for path in candidates:
        rel = str(path)
        probe = active.get(rel) or {}
        entry = {"amd64_active": probe.get("amd64"), "arm64_active": probe.get("arm64")}
        state = analyzer_common.amd64_target_state(entry)
        if rel in reasons or state == "unverified":
            unresolved.append({"file": rel, "reason": reasons.get(rel, "classify returned no verdict")})
        elif state == "target":
            admitted.append(path)
        elif (probe["amd64"] is False and probe["arm64"] is False
              and analyzer_common.arch_filename_component(path.name, "amd64")):
            inactive.append(path)
    return admitted, unresolved, inactive


def _constraint_discover(project, args):
    """实时发现由同一批构建判定筛选所有文件。"""
    admitted, unresolved, _ = _finish_discover(project, args, _list_asm_candidates(project))
    return admitted, unresolved


def _resolve_go_version(args, built):
    """提取器构建回显的 Go 版本优先；缺失时向启动器查询。"""
    return built.get("go_version") or subprocess.run(
        [args.build_go or "go", "env", "GOVERSION"], cwd=args.work_dir,
        env={**os.environ, "GOTOOLCHAIN": "local", "GOWORK": "off"},
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.strip()


def _extract(args):
    project = args.project_root
    diagnostic_only = False
    if not args.amd64:
        # 先清点候选：无任何候选时直接报错，不为空项目构建提取器。
        candidates = _list_asm_candidates(project)
        if not candidates:
            raise ValueError("no amd64 assembly found; select a .s file with --amd64")
        # 判定与提取复用同一离线缓存；显式文件清单不走默认发现。
        built = prepare.prepare(project, args.work_dir, args.build_go)
        args.extractor = Path(built["binary"])
        args.amd64, unresolved, inactive = _finish_discover(project, args, candidates)
        if not args.go_version:
            args.go_version = _resolve_go_version(args, built)
        args.constraint_unresolved = unresolved
        if not args.amd64 and inactive:
            # 文件已由两端实际判定排除。只在无迁移目标时提取诊断，不将其当成迁移入口。
            args.amd64 = inactive
            diagnostic_only = True
        if not args.amd64:
            detail = "".join(f"; {item['file']}: {item['reason']}" for item in unresolved[:4])
            context = getattr(args, "constraint_context", None) or {}
            judged = (f" (judged under go {context.get('go_version', '')} tags='{context.get('tags', '')}'"
                      f" amd64-level={context.get('amd64_level', 1)} cgo={bool(context.get('cgo'))})"
                      if context.get("classified") else "")
            raise ValueError("no amd64 assembly found; select a .s file with --amd64"
                             + (f" (constraint unresolved{detail})" if unresolved else "")
                             + judged)
    # 参数检查优先于构建，复用与阶段 4 相同的 Go 前端和文件校验。
    run.selected_files(project, args)
    if getattr(args, "extractor", None) is None:
        built = prepare.prepare(project, args.work_dir, args.build_go)
        args.extractor = Path(built["binary"])
        if not args.go_version:
            args.go_version = _resolve_go_version(args, built)
    graph = run.run(args, graph_only=True, syntax_nodes=False)
    if diagnostic_only and any(fn.get("build_active") for fn in graph["functions"]):
        raise ValueError("an assembly file became active after classification; re-run discovery")
    return graph


def _read_cpg(args):
    graph = json.loads(args.cpg.read_text(encoding="utf-8"))
    project = args.project_root
    if project:
        # 带源码重放先核对构建配置；源码摘要与候选文件集在读取片段前由 brief.build_briefs 统一核对。
        run.verify_replay_build(graph, run.requested_build(args))
    current = cpg.graph_for_analysis(graph, consume=True, syntax_nodes=False)
    if current is None:
        raise ValueError("expected a plan9-cfg cpg.json with typed instructions and graph edges")
    return current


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
        diagnostics = graph.get("diagnostics", []) + graph.get("host_diagnostics", [])
        constraint_diagnostics = getattr(args, "constraint_unresolved", [])
        problems = diagnostics or constraint_diagnostics
        raise brief.QueryError(
            "unsupported" if problems else "no-active",
            f"no active amd64 function; check tags and inputs: {problems[:4]}",
            diagnostics=diagnostics, inactive_diagnostics=graph.get("inactive_diagnostics", []),
            next="check build constraints and extraction diagnostics",
            **({"constraint_diagnostics": constraint_diagnostics} if constraint_diagnostics else {}),
        )
    if args.function:
        selected = brief._resolve_function({"functions": active}, args.function)
        graph["functions"] = [selected]
    del active
    target_assets = getattr(args, "target_assets", None)
    if getattr(args, "summary_only", False):
        report = Report(None, graph, per_function=True, target_assets=target_assets)
        result = brief.build_briefs(graph, project, report=report, consume=True,
                                    summary_only=True, target_assets=target_assets)
    else:
        _, index = export(graph, project, dest, brief.build_briefs, brief.render_markdown,
                          consume=True, target_assets=target_assets)
        result = {"status": index["status"], "function_count": index["function_count"],
                  "index": str(dest / "index.json"), "briefs": str(dest / "briefs.md")}
    unresolved = getattr(args, "constraint_unresolved", None) or []
    if unresolved:
        # 默认发现中判定失败的候选显式带文件与原因输出，不静默丢失。
        result["constraint_diagnostics"] = unresolved
    context = getattr(args, "constraint_context", None) or {}
    if context:
        # 判定上下文随结果输出：与预检 constraint_context 核对，标签/等级/cgo/版本不同
        # 时结论不可互相套用，需按实际参数重扫。
        result["constraint_context"] = context
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, help="Go 项目目录，按两端构建约束筛选待迁移汇编")
    parser.add_argument("--amd64", type=Path, action="append", default=[], help="显式选择 .s，可重复，路径相对项目根")
    parser.add_argument("--cpg", type=Path, help="从已有 cpg.json 重放，省略 --project-root 时无需源码和 Go")
    parser.add_argument("--work-dir", type=Path, required=True, help="项目外的工作目录")
    parser.add_argument("--function", help="仅输出一个生效的函数名或完整 ID，重名时报错并列出 ID")
    parser.add_argument("--tag", help="隔离输出到 analysis/<tag>/")
    parser.add_argument("--summary-only", action="store_true",
                        help="批量筛查时只向 stdout 输出逐函数摘要，不写 analysis 明细，不可用于计划生成或验收")
    parser.add_argument("--build-go", help="离线构建提取器的 Go >= 1.23")
    parser.add_argument("--go-version", help="源码构建约束使用的版本，如 go1.23")
    parser.add_argument("--tags", default="", help="逗号分隔的项目构建标签")
    parser.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--cgo", action="store_true")
    parser.add_argument("--baseline-tag", default=run.DEFAULT_BASELINE_TAG,
                        help="negative build tag selecting the pure-Go baseline build; used to locate the Go "
                             "implementation of each assembly entry and of its callers (pass '' to disable)")
    parser.add_argument("--target-assets", type=Path, default=None,
                        help="optional external target-mapping assets directory for L4 matching")
    parser.set_defaults(arm64=[], module=None, revision=None)
    args = parser.parse_args()
    # 明细和摘要都按函数释放查询索引，减少循环回收时对整包长寿命图的反复遍历。
    thresholds = gc.get_threshold()
    batch = gc.isenabled() and 0 < thresholds[0] < 10_000
    try:
        if batch:
            gc.set_threshold(10_000, *thresholds[1:])
        result = analyze(args)
    except brief.QueryError as exc:
        result = exc.document()
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result = {"error": {"message": str(exc)}}
    finally:
        if batch:
            gc.set_threshold(*thresholds)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":") if args.summary_only else None))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
