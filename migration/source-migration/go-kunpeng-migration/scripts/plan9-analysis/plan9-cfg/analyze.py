#!/usr/bin/env python3
"""从 Go 项目、包、指定汇编或已有 CPG 提取 AMD64 指令语义、数据流及结构模式。"""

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
from analysis_report import Report, SCHEMA_VERSION, export
from plan9_frame import SCOPE_MODES


def add_discovery_argument(parser):
    parser.add_argument("--include-auxiliary", action="store_true",
                        help="Include vendor, testdata and underscore directories during automatic assembly discovery")
    parser.add_argument("--exclude-file", action="append", default=[],
                        help="Project-relative POSIX path skipped during assembly discovery (repeatable; never opened)")
    parser.add_argument("--exclude-preflight", type=Path, default=None,
                        help="preflight.json whose Sonic Native .s paths are skipped during assembly discovery")


def _normalize_rel_path(value):
    """把排除路径规整成相对项目根的 POSIX 形式，便于与发现结果比对。"""
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _preflight_sonic_native_paths(preflight):
    """只读 preflight.json，返回 Sonic Native 汇编的相对路径（去重）；JSON 非法时抛 ValueError。"""
    doc = json.loads(Path(preflight).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"preflight document must be a JSON object: {preflight}")
    project = doc.get("project") or {}
    if not isinstance(project, dict):
        raise ValueError(f"preflight project must be a JSON object: {preflight}")
    plan9 = project.get("plan9_asm") or {}
    ownership = project.get("file_ownership") or {}
    entries = list(plan9.get("sonic_native_asm_files") or []) if isinstance(plan9, dict) else []
    if isinstance(ownership, dict):
        entries += list(ownership.get("sonic_native_asm") or [])
    paths = []
    for entry in entries:
        rel = entry.get("path") if isinstance(entry, dict) else entry
        rel = _normalize_rel_path(rel) if isinstance(rel, str) else ""
        if rel and rel not in paths:
            paths.append(rel)
    return paths


def _resolve_exclude_files(args):
    """合并 --exclude-file 与 --exclude-preflight 的排除路径；都未指定时返回空集合。"""
    excluded = set()
    for value in getattr(args, "exclude_file", None) or []:
        rel = _normalize_rel_path(value)
        if rel:
            excluded.add(rel)
    preflight = getattr(args, "exclude_preflight", None)
    if preflight is not None:
        excluded.update(_preflight_sonic_native_paths(preflight))
    return excluded


def _walk_asm_candidates(project, include_auxiliary=False, exclude_files=None):
    """单次遍历 .s 候选，使用与旧清单相同的目录边界；命中 exclude_files 的相对路径直接跳过。"""
    excluded = {_normalize_rel_path(item) for item in (exclude_files or ()) if str(item).strip()}
    for directory, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (
            include_auxiliary or not d.startswith("_") and d not in ("vendor", "testdata")
        ))
        for name in sorted(files):
            if name.endswith(".s") and not name.startswith((".", "_")):
                path = Path(directory) / name
                if excluded:
                    try:
                        rel = path.relative_to(project).as_posix()
                    except ValueError:
                        rel = ""
                    if _normalize_rel_path(rel) in excluded:
                        # 排除路径在发现阶段即跳过：不 lstat、不读取文件内容。
                        continue
                yield path


def _discover(project, exclude_files=None):
    """为冻结清单保留原有文件名候选规则，实时分析使用构建判定。"""
    for path in _walk_asm_candidates(project, exclude_files=exclude_files):
        if analyzer_common.arch_filename_component(path.name, "amd64"):
            yield path.relative_to(project)


def _iter_asm_candidates(project, include_auxiliary=False, exclude_files=None):
    """按构建发现边界迭代普通汇编文件，忽略软链接和特殊文件。"""
    for path in _walk_asm_candidates(project, include_auxiliary, exclude_files):
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                yield path.relative_to(project)
        except OSError:
            continue


def _list_asm_candidates(project, include_auxiliary=False, exclude_files=None):
    """收集待判定的普通汇编文件，忽略软链接和特殊文件。"""
    return list(_iter_asm_candidates(project, include_auxiliary, exclude_files))


def _finish_discover(project, args, candidates):
    """按两端生效情况区分迁移目标、可取诊断的未生效文件和未判定文件。"""
    if not candidates:
        return [], [], []
    outcome = prepare.classify_constraints(
        project, args.work_dir, args.build_go, [str(path) for path in candidates],
        tags=args.tags, go_version=args.go_version or "",
        amd64_level=args.amd64_level, cgo=args.cgo, extractor=getattr(args, "extractor", None),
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
    admitted, unresolved, _ = _finish_discover(
        project, args,
        _list_asm_candidates(project, getattr(args, "include_auxiliary", False), _resolve_exclude_files(args)),
    )
    return admitted, unresolved


def _prepare_extraction(args):
    """分类与提取共用提取器、项目 Go 版本，显式的提取器无需重新构建。"""
    built = {}
    if args.extractor is None:
        built = prepare.prepare(args.project_root, args.work_dir, args.build_go, args.goproxy, args.gosumdb)
        args.extractor = Path(built["binary"])
        args.build_go = built["go_launcher"]
    args.extractor = run.checked_extractor(args.project_root, args.extractor)
    if not args.go_version:
        if args.project_go or not built:
            args.go_version = run.project_go_version(args.project_root, args.project_go or args.build_go)
        else:
            args.go_version = built["go_version"]


def _extract(args):
    project = args.project_root
    diagnostic_only = False
    explicit = bool(args.amd64)
    discover = args.package_dir is None and not explicit
    if discover:
        candidates = _list_asm_candidates(
            project, getattr(args, "include_auxiliary", False), _resolve_exclude_files(args)
        )
        if not candidates:
            raise brief.QueryError("no-asm", "no amd64 assembly found; select a .s file with --amd64",
                                   next="check the project path or select a file with --amd64")
    elif explicit:
        run.selected_files(project, args)
    # 包选择与显式文件分析都要核对两端 Go 声明。批量发现仍按源端逐文件提取。
    args.paired_go_hosts = not discover and not args.layout_dir
    # 仅自动发现的 AMD64 提取允许按嵌套标准库模块自动定位 go_asm.h 布局；显式选择流程不变。
    args.auto_header_layout = discover
    _prepare_extraction(args)
    if discover:
        args.amd64, unresolved, inactive = _finish_discover(project, args, candidates)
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
            raise brief.QueryError(
                "unsupported" if unresolved else "no-asm",
                "no amd64 assembly found; select a .s file with --amd64"
                + (f" (constraint unresolved{detail})" if unresolved else "") + judged,
                constraint_diagnostics=unresolved, next="check assembly files and build constraints")
    graph = run.run(args, graph_only=True, syntax_nodes=False)
    if diagnostic_only and any(fn.get("build_active") for fn in graph["functions"]):
        raise ValueError("an assembly file became active after classification; re-run discovery")
    return graph


def _read_cpg(args):
    graph = json.loads(args.cpg.read_text(encoding="utf-8"))
    project = args.project_root
    if project:
        # 带源码重放先核对构建配置，源码摘要与候选文件集在裁剪函数前统一核对。
        run.verify_replay_build(graph, run.requested_build(args))
        prepare.verify_builtin_headers(project, graph, args.build_go)
    current = cpg.graph_for_analysis(graph, consume=True, syntax_nodes=False)
    if current is None:
        raise ValueError("expected a plan9-cfg cpg.json with typed instructions and graph edges")
    return current


def _analysis_paths(args):
    """在构建或发布前核对参数组合和输出边界。"""
    if getattr(args, "include_auxiliary", False) and (args.cpg or args.package_dir is not None or args.amd64 or args.arm64):
        raise ValueError("--include-auxiliary requires automatic assembly discovery")
    if not args.project_root and not args.cpg:
        raise ValueError("provide --project-root or --cpg")
    if args.cpg and (args.amd64 or args.arm64 or args.layout_dir or args.package_dir is not None or args.extractor):
        raise ValueError("--cpg cannot be combined with source selection or --extractor")
    if args.cpg and (getattr(args, "exclude_file", None) or getattr(args, "exclude_preflight", None)):
        raise ValueError("--cpg cannot be combined with --exclude-file or --exclude-preflight")
    if args.package_dir is not None and (args.amd64 or args.arm64):
        raise ValueError("--package-dir cannot be combined with --amd64 or --arm64")
    if args.package_dir is None and not args.amd64 and (args.arm64 or args.layout_dir):
        raise ValueError("--arm64 or --layout-dir requires an explicit --amd64 input")
    if args.summary_only and args.save_cpg:
        raise ValueError("--summary-only cannot be combined with --save-cpg")
    tag = run._validate_tag(args.tag)
    if args.package_dir is not None and not (tag or args.out_dir or args.summary_only):
        raise ValueError("--package-dir requires --tag or --out-dir for published analysis")
    out = run.absolute_directory(args.out_dir.absolute(), "--out-dir", False) if args.out_dir else None
    if args.work_dir:
        args.work_dir = run.absolute_directory(args.work_dir.absolute(), "--work-dir", False)
    elif out:
        args.work_dir = run.absolute_directory(out.parent / (".plan9-work-" + out.name), "--work-dir", False)
    elif not (args.cpg and args.summary_only):
        raise ValueError("provide --work-dir or --out-dir")
    dest = out
    if not args.summary_only and dest is None:
        dest = args.work_dir / "analysis" / (tag or "")
        run.reject_symlinks(dest)
    if args.project_root:
        project = run.absolute_directory(args.project_root.absolute(), "--project-root", True)
        args.project_root = project
        if args.work_dir and args.work_dir.is_relative_to(project):
            raise ValueError("work directory must be outside the project")
        if dest and prepare.overlaps(project, dest):
            raise ValueError("analysis output must be outside the project")
    return dest


def analyze(args):
    dest = _analysis_paths(args)
    project = args.project_root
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
    selected = brief._resolve_function({"functions": active}, args.function) if args.function else None
    del active
    # SDK 宿主可能依赖同包其他汇编文件。先核验完整输入，再缩小报告和已保存 CPG 的范围。
    builder = brief.checked_brief_builder(graph, project, extractor=args.extractor, build_go=args.build_go,
                                          work_dir=args.work_dir)
    if selected is not None and len(graph["functions"]) > 1:
        graph["partial_assembly_scope"] = True
        graph["functions"] = [selected]
    scope = getattr(args, "scope", "repo-callstack")
    if args.summary_only:
        report = Report(None, graph, per_function=True)
        result = builder(graph, project, report=report, consume=True, summary_only=True, scope=scope)
    else:
        _, index = export(graph, project, dest, builder, brief.render_markdown,
                          consume=True, save_cpg=args.save_cpg, scope=scope)
        result = {
            "schema_version": SCHEMA_VERSION, "mode": "L0-L3",
            "status": index["status"], "function_count": index["function_count"],
            "assets_sha256": index["assets_sha256"], "engine_sha256": index["engine_sha256"],
            "analysis_dir": str(dest), "index": str(dest / "index.json"),
            "briefs": str(dest / "briefs.md"), "briefs_json": str(dest / "briefs.json"),
        }
        if args.save_cpg:
            result["cpg"] = str(dest / "cpg.json")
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


def add_arguments(parser):
    """独立入口和包内命令共享参数定义与分析实现。"""
    add_discovery_argument(parser)
    parser.add_argument("--project-root", type=Path, help="Go 项目根目录，未指定输入时按构建约束发现汇编")
    parser.add_argument("--package-dir", type=Path, help="项目相对包目录，根包用 .，选择生效的 AMD64 源及 ARM64 对端")
    for arch in run.ARCHITECTURES:
        parser.add_argument("--" + arch, type=Path, action="append", default=[],
                            help="显式选择 .s，可重复，路径相对项目根，与 --package-dir 互斥")
    parser.add_argument("--layout-dir", type=Path, action="append", default=[],
                        help="补充只读 Go 布局目录，不选择额外汇编，可重复")
    parser.add_argument("--module", help="源码模块标识")
    parser.add_argument("--revision", help="源码修订标识")
    parser.add_argument("--cpg", type=Path, help="从已有 cpg.json 重放，省略 --project-root 时无需源码和 Go")
    parser.add_argument("--work-dir", type=Path, help="项目外工作目录，已传 --out-dir 或只重放摘要时可省略")
    parser.add_argument("--out-dir", type=Path, help="指定分析输出目录，覆盖 <work-dir>/analysis/<tag>/")
    parser.add_argument("--save-cpg", action="store_true", help="在分析输出目录一并保存可重放的 cpg.json")
    parser.add_argument("--extractor", type=Path, help="使用已准备的项目外提取器，跳过构建")
    parser.add_argument("--project-go", help="查询项目 GOVERSION 的 Go 启动器，--go-version 优先")
    parser.add_argument("--goproxy", default="off", help="构建提取器的 GOPROXY，默认 off")
    parser.add_argument("--gosumdb", default="off", help="构建提取器的 GOSUMDB，默认 off")
    parser.add_argument("--function", help="仅输出一个生效的函数名或完整 ID，重名时报错并列出 ID")
    parser.add_argument("--tag", help="隔离输出到 analysis/<tag>/")
    parser.add_argument("--summary-only", action="store_true",
                        help="批量筛查时只向 stdout 输出逐函数摘要，不写分析明细或 CPG")
    parser.add_argument("--build-go", help="离线构建提取器的 Go >= 1.23")
    parser.add_argument("--go-version", help="源码构建约束使用的版本，如 go1.23")
    parser.add_argument("--tags", default="", help="逗号分隔的项目构建标签")
    parser.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--cgo", action="store_true")
    parser.add_argument("--baseline-tag", default=run.DEFAULT_BASELINE_TAG,
                        help="negative build tag selecting the pure-Go baseline build; used to locate the Go "
                             "implementation of each assembly entry and of its callers (pass '' to disable)")
    parser.add_argument("--scope", choices=SCOPE_MODES, default="repo-callstack",
                        help="function admission scope: repo-callstack (default), all-go-hosts, or all")


def run_analysis(args):
    # 明细和摘要都按函数释放查询索引，减少循环回收时对整包长寿命图的反复遍历。
    thresholds = gc.get_threshold()
    batch = gc.isenabled() and 0 < thresholds[0] < 10_000
    try:
        if batch:
            gc.set_threshold(10_000, *thresholds[1:])
        result = analyze(args)
    except brief.QueryError as exc:
        result = exc.document()
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {"error": {"type": type(exc).__name__, "message": str(exc)}}
    finally:
        if batch:
            gc.set_threshold(*thresholds)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    result = run_analysis(args)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":") if args.summary_only else None))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
