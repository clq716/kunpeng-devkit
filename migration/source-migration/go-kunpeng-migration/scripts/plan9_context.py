#!/usr/bin/env python3
"""为通道 B 入口生成上下文包：把通过一致性准入的 Go 参考与静态证据汇成一份 JSON，供编写 C/ACLE 时阅读。

读取 `matching/<tag>/migration-briefs.json`，为包内每个通道 B 入口写入
`$WORK_DIR/build/csrc/<包>/<入口>.context.json`，合并五类材料：Go 参考源码与一致性准入、
Go 签名与 ABI0 帧布局、循环结构摘要与只读常量表、原子库原语索引、按算法信号召回的参考内核与手册。

用法：
  python3 -B plan9_context.py --work-dir "$WORK_DIR" --analysis-dir analysis/<tag> --package <pkg> \
      --project-root "$PROJECT_ROOT" [--symbol SYM ...]

Go 参考只作规格参考与差分对照，上下文包标明它禁止作为交付件。只读项目目录、分析结果与匹配结果。
退出码：0 成功（含没有通道 B 入口），1 输入错误或匹配结果过期。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import ensure_plan9_analyzer  # noqa: E402

ensure_plan9_analyzer()

from asset_registry import CHANNEL_B_SEEDS, CROSS_BUILD, load_registry, primitive_catalogue, reference_sources  # noqa: E402
from plan9_api import evidence, run  # noqa: E402
from plan9_binding import registry_digest  # noqa: E402

CONTEXT_SCHEMA = 1
USAGE = (
    "Reading material for writing freestanding C/ACLE. The Go reference is a specification and a differential "
    "oracle only: never ship it, and never translate it as the deliverable without the differential."
)


def _recalled(row: Dict[str, Any], registry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按名称、指令信号、魔数与领域标签召回的参考（内核、骨架、手册），附资产目录里的位置。

    清单来自匹配结果的 `references`，已在匹配时取过前几项；这里不再排序或截断。
    """
    optimizations = registry.get("optimizations") or {}
    located = []
    for item in row.get("references") or []:
        if item.get("kind") == "playbook":
            path = (optimizations.get("playbooks", {}).get(item["id"]) or {}).get("_path")
        else:
            path = (optimizations.get("kernels" if item.get("kind") == "kernel" else "skeletons", {}).get(item["id"]) or {}).get("_dir")
        located.append({**item, "path": path})
    return located


def cross_build_fields(consistency: Dict[str, Any]) -> Dict[str, Any]:
    """对照是其他构建下的同名实现时，标明它生效的构建条件与应采用的差分方式。

    孪生与入口同名，同进程对拍等于拿候选比自己。差分要用 `go_dual_build_diff.py` 在启用汇编的构建与让孪生生效的
    构建之间做；交付的 arm64 汇编生效后，孪生的构建约束须收窄，二者不能在同一构建里同时定义这个名字。
    """
    reference = consistency.get("reference") or {}
    if consistency.get("kind") != CROSS_BUILD:
        return {}
    return {
        "build_conditions": list(reference.get("conditions") or []),
        "differential": "cross-build-tags",
        "differential_note": "Run go_dual_build_diff.py between the build that enables the candidate assembly and the build that "
                             "enables this implementation; never call it in process, it shares the entry's Go name. Narrow its "
                             "build constraint so it does not define the name in the delivered arm64 build.",
    }


def build_context(
    row: Dict[str, Any], references: Optional[Dict[str, Dict[str, Any]]], fn: Dict[str, Any],
    registry: Dict[str, Any], project_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """由一行摘要、对应的 function.json 与三库登记表汇成上下文包。

    Go 参考源码优先取项目里的完整函数体，没有项目目录时退回摘要文档里截断的片段并标明 `complete` 为 False。
    """
    sources = reference_sources(row, references, project_root)
    consistency = row.get("oracle_consistency") or {}
    reference = consistency.get("reference") or {}
    source = sources.get(reference.get("ref")) or {}
    host = row.get("go_host") or {}
    return {
        "schema_version": CONTEXT_SCHEMA,
        "usage": USAGE,
        "entry": {
            "symbol": (row.get("symbol") or "").lstrip("·"), "package": host.get("package", ""), "file": row.get("file", ""),
            "line": row.get("line", 0), "function_id": row.get("function_id"), "channel": row.get("channel"),
            "migration_route": row.get("migration_route"), "c_seed_route": row.get("c_seed_route"),
            "recommended_tiers": row.get("recommended_tiers") or [],
            "refactor_strategy": (row.get("simd_profile") or {}).get("refactor_strategy"),
        },
        "oracle_consistency": consistency,
        "reference": {
            "kind": (consistency.get("kind") or "upstream-c") if row.get("c_seed_route") in CHANNEL_B_SEEDS else None,
            "function": reference.get("function", ""), "receiver": reference.get("receiver", ""),
            "file": source.get("file") or reference.get("file", ""), "lines": source.get("lines") or reference.get("lines"),
            "roles": reference.get("roles") or [], "signature": next(
                (item.get("signature") for item in row.get("go_references") or [] if item.get("ref") == reference.get("ref")), ""),
            "source": source.get("text", ""), "complete": bool(source) and not source.get("truncated"),
            "upstream_c": row.get("upstream_c_source"),
        } | cross_build_fields(consistency),
        "abi0": {
            "signature": host.get("signature", ""), "frame": fn.get("frame"), "text_frame": fn.get("text_frame"),
            "gc_pointer_slots": host.get("gc_pointer_slots") or [],
            "numeric_types": host.get("numeric_types") or {},
        },
        "optimization": row.get("optimization"),
        "data_tables": fn.get("data_tables", row.get("data_tables")),
        "evidence": {
            "static_analysis": row.get("static_analysis"), "queryable": row.get("queryable") or [],
            "callers": row.get("callers") or [], "dispatch": row.get("dispatch") or [],
        },
        "primitives": {
            # 精简目录按角色区分：managed-region 须走受控注入，advisory-inline 与 building-block 可直接 #include。
            "headers": primitive_catalogue(registry),
            "recalled": {
                "bindable": row.get("bindable") or [], "manual_candidates": row.get("manual_candidates") or [],
                "advisory": [item.get("id") for item in row.get("advisory_sites") or []],
            },
        },
        "references": _recalled(row, registry),
    }


def package_contexts(
    work_dir: Path, analysis_dir: Path, package: str, project_root: Optional[Path] = None,
    symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """为包内的通道 B 入口写出上下文包，返回写入与跳过的入口清单。

    匹配结果必须对应当前分析索引与当前三库，否则要求先重跑 `plan9_match.py`。
    """
    work = run.absolute_directory(work_dir.absolute(), "--work-dir", True)
    source = run.absolute_directory((work / analysis_dir).absolute(), "--analysis-dir", True)
    rel = source.relative_to(work / "analysis")
    if len(rel.parts) > 1:
        raise ValueError("expected analysis/<tag> under --work-dir")
    package_dir = Path(package)
    if not package or package_dir.is_absolute() or ".." in package_dir.parts or package_dir.as_posix() != package:
        raise ValueError("expected a project-relative package directory")
    matched = work / "matching" / rel
    run.reject_symlinks(matched)
    index = json.loads((matched / "index.json").read_text(encoding="utf-8"))
    if (index.get("analysis_index_sha256") != evidence.file_digest(source / "index.json")
            or index.get("assets_sha256") != registry_digest()):
        raise ValueError("stale matching result; rerun plan9_match.py match for this analysis")
    doc = json.loads((matched / "migration-briefs.json").read_text(encoding="utf-8"))
    if evidence.file_digest(matched / "migration-briefs.json") != index.get("briefs_sha256"):
        raise ValueError("migration-briefs.json changed since matching; rerun plan9_match.py match")
    registry = load_registry()
    function_index = {item["function_id"]: item for item in index.get("functions") or []}
    project = run.absolute_directory(project_root.absolute(), "--project-root", True) if project_root else None
    wanted = {symbol.lstrip("·") for symbol in symbols or []}
    written, skipped = [], []
    target = work / "build" / "csrc" / package
    for row in doc.get("briefs") or []:
        if Path(row.get("file", "")).parent.as_posix() != package or row.get("variant_role") == "redundant-x86-tier":
            continue
        name = (row.get("symbol") or "").lstrip("·")
        if wanted and name not in wanted:
            continue
        if row.get("channel") != "B":
            skipped.append({"symbol": name, "channel": row.get("channel"), "scope": row.get("scope_status"),
                            "reason": "not a channel B entry"})
            continue
        item = function_index.get(row.get("function_id"))
        directory = source / row["static_analysis"]["directory"] if item and row.get("static_analysis") else None
        path = directory / "function.json" if directory else None
        if not path or not path.is_file() or evidence.file_digest(path) != item["evidence_sha256"].get("function.json"):
            raise ValueError(f"missing or changed function.json for {name}; rerun plan9_match.py match")
        context = build_context(row, doc.get("references"), json.loads(path.read_text(encoding="utf-8")), registry, project)
        target.mkdir(parents=True, exist_ok=True)
        output = target / f"{name}.context.json"
        evidence.write_json(output, context, stream=False)
        written.append(str(output))
    unknown = wanted - {(row.get("symbol") or "").lstrip("·") for row in doc.get("briefs") or []
                        if Path(row.get("file", "")).parent.as_posix() == package}
    if unknown:
        raise ValueError(f"no brief row for symbol(s) {', '.join(sorted(unknown))} in package {package}")
    return {"status": "ok", "package": package, "written": written, "skipped": skipped}


def main() -> int:
    """命令行入口：解析参数，写出上下文包，以 JSON 输出结果。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--analysis-dir", type=Path, required=True, help="analysis/<tag> relative to work-dir")
    parser.add_argument("--package", required=True, help="project-relative Go package directory")
    parser.add_argument("--project-root", type=Path, help="read complete Go reference bodies from the project")
    parser.add_argument("--symbol", action="append", default=[], help="only these entry symbols (repeatable)")
    args = parser.parse_args()
    try:
        result = package_contexts(args.work_dir, args.analysis_dir, args.package, args.project_root, args.symbol)
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, AttributeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
