#!/usr/bin/env python3
"""从现有声明和分析结果生成只读资产依赖图、变更影响清单或缺口归因。"""

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_targets(graph, subset=None, *, extra_kinds=(), extra_relations=()):
    """按验收单元选择节点。指令形态归属操作码，输出类型归属规则。"""
    relations = {"opcode", "emits", "defines", *extra_relations}
    kinds = {"opcode", "rule", *extra_kinds}
    selected = {n["id"] for n in (subset if subset is not None else graph)["nodes"]}
    owners = {e["from"] for e in graph["edges"]
              if e["to"] in selected and e["relation"] in relations}
    selected.update(owners)
    return [n for n in graph["nodes"] if n["id"] in selected and n.get("resolution") != "runtime"
            and (n["kind"] in kinds
                 or n["kind"] == "architecture" and "source" in n)]


def attach_cases(graph, inventory, *, select=test_targets):
    """把外置用例的被测资产关联到图。未标注与已经验收严格区分。"""
    if inventory.get("schema_version") != 1 or not inventory.get("cases"):
        raise ValueError("需要独立验收清单的 schema_version 和 cases")
    ids = set()
    names = {}
    for node in select(graph):
        names.setdefault((node["level"], node["name"]), []).append(node)
    for case in inventory["cases"]:
        entry = names.get((case["layer"], case["asset"]), [])
        if len(entry) != 1 or case["id"] in ids:
            raise ValueError(f"用例重复、目标缺失或有歧义: {case['id']}")
        ids.add(case["id"])
        entry[0].setdefault("cases", []).append({k: case[k] for k in ("id", "category", "file")})


def project_audit(graph, directory, function):
    from asset_gaps import Audit
    return inspect_directory(Audit(graph, examples=True), directory, function)


def inspect_directory(audit, directory, function):
    from asset_gaps import read
    directory = directory.resolve()
    index = read(directory / "index.json")
    if not index["functions"] or index["function_count"] != len(index["functions"]):
        raise ValueError("索引入口为空或总数不符")
    audit.project(directory.name, index["status"], index)
    seen = set()
    for item in index["functions"]:
        if function and item["function_id"] != function:
            continue
        folder = (directory / item["directory"]).resolve()
        if folder.parent != directory or folder in seen:
            raise ValueError(f"明细路径越界或重复: {folder}")
        seen.add(folder)
        audit.inspect(directory.name, folder, item)
    if not seen:
        raise ValueError(f"未找到入口: {function}")
    return audit.result()


def run_cli(description, build_graph, inspect, select):
    parser = argparse.ArgumentParser(description=description)
    commands = parser.add_subparsers(dest="cmd", required=True)
    graph_cmd = commands.add_parser("graph", help="输出声明依赖图及未发现静态消费者的类型")
    impact = commands.add_parser("impact", help="查询节点的上游、下游与受影响的用例")
    for sub in (graph_cmd, impact):
        sub.add_argument("--cases", type=Path, help="外置验收 --inventory-only 生成的用例清单")
    impact.add_argument("--node", required=True, help="带类型的 ID，例如 rule:indexed-read-before-write")
    impact.add_argument("--direction", choices=("upstream", "downstream", "both"), default="both")
    impact.add_argument("--direct", action="store_true", help="仅查询一跳")
    audit = commands.add_parser("gaps", help="对已有结果做归因，不运行项目")
    audit.add_argument("--analysis-dir", type=Path, required=True, help="含 index.json 的结果目录")
    audit.add_argument("--function", help="仅看指定的完整 function_id，项目诊断仍保留")
    args = parser.parse_args()
    try:
        import plan9_asset_graph
        from asset_gaps import read, load_policy
        load_policy()
        graph = build_graph()
        errors = [d for d in graph["diagnostics"] if d["severity"] == "error"]
        if args.cmd == "gaps":
            if errors:
                raise ValueError(f"依赖图有未解决的错误: {errors[:3]}")
            result = inspect(graph, args.analysis_dir, args.function)
        else:
            if args.cases:
                attach_cases(graph, read(args.cases), select=select)
            result = (plan9_asset_graph.impact(graph, args.node, args.direction, transitive=not args.direct)
                      if args.cmd == "impact" else graph)
            if errors:
                result["errors"] = errors
            if args.cases:
                targets = select(graph, result)
                result["case_ids"] = sorted(c["id"] for n in targets for c in n.get("cases", ()))
                result["untested"] = sorted(n["id"] for n in targets if not n.get("cases"))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return int(bool(errors))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(json.dumps({"error": {"type": type(exc).__name__, "message": str(exc)}}, ensure_ascii=False))
        return 1


def main():
    from plan9_asset_graph import build_graph
    return run_cli(__doc__, build_graph, project_audit, test_targets)


if __name__ == "__main__":
    raise SystemExit(main())
