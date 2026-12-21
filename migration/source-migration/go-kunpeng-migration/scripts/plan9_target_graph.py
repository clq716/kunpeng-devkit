#!/usr/bin/env python3
"""在源端依赖图上核对三库引用、实现文件、用例和匹配结果。"""

from collections import Counter
from pathlib import Path
import sys

sys.dont_write_bytecode = True

from script_common import ensure_plan9_analyzer

ensure_plan9_analyzer()

import asset_registry
from plan9_api import asset_audit, asset_gaps, build_declarations, file_digest, impact, unconsumed


def _recall(g, target, rules):
    for field, kind in (("isa_tags_any", "isa"), ("exclude_isa_tags", "isa"),
                        ("amd64_signals_any", "signal"), ("opcodes_any", "opcode")):
        for name in rules.get(field, ()):
            name = name.upper() if kind == "opcode" else name
            g.link(g.runtime(kind, name, "recall"), target, field, resolution="hint")


def _registry(g, registry, specs):
    base = Path(registry["base_dir"]).resolve()
    sites = asset_registry.declared_sites(registry)
    opts = registry["optimizations"]

    def site(name, target, relation):
        if name in sites:
            g.link("fact:" + name, target, relation)
        else:
            # 区域事实由函数内分析产生。仅凭同名不能推断某个 JSON 规则提供了该站点。
            g.link(g.runtime("region", name, "recognition"), target, relation, resolution="runtime")

    def file(target, path, relation, **details):
        path = Path(path)
        if path.is_absolute() or ".." in path.parts or not (base / path).resolve().is_relative_to(base):
            raise ValueError(f"invalid implementation path for {target}: {path}")
        key = g.node("implementation", path.as_posix(), "implementation")
        g.link(target, key, relation, **details)
        if not (base / path).is_file():
            g.issue(key, "missing-file", f"缺少 {target} 引用的文件 {path}")

    def references(target, entry):
        for path in entry.get("uses_atoms", ()):
            file(target, path, "uses_atoms")
        _recall(g, target, entry.get("match_rules", {}))

    def optimization(target, kind, name):
        key = f"{kind}:{name}"
        if key not in g.nodes:
            g.issue(target, "missing-optimization", f"未注册 {key}")
        else:
            g.link(target, key, "optimization_ref" if target.startswith("operator:") else "skeleton_ids")

    for header, manifest in registry["atoms"]["primitives"].items():
        for f in manifest["functions"]:
            name = header + "." + f["name"]
            target = g.node("primitive", name, "L4", source=manifest["_path"], tier=f.get("tier"))
            file(target, Path(manifest["_path"]).parent / manifest["header"], "implementation")
            for hint in manifest.get("replaces_x86", ()):
                # 注册表只按完整操作码或 ISA 标签召回，不把助记符片段扩成指令族。
                keys = [key for key in ("opcode:" + hint.upper(), "isa:" + hint.upper()) if key in g.nodes]
                for key in keys or [g.runtime("hint", hint, "recall")]:
                    g.link(key, target, "replaces_x86", resolution="hint")
            for op in f.get("operations", ()):
                site(op, target, "operations")
            if name in specs:
                spec = specs[name]
                g.link("fact:" + spec["pattern"], target, "analysis_binding", contract=spec)
    for kind in ("kernel", "skeleton"):
        for name, meta in opts[kind + "s"].items():
            directory = Path(meta["_dir"])
            key = g.node(kind, name, "L4", source=(directory / "meta.json").as_posix())
            references(key, meta)
            if meta["operator_id"] not in registry["operators"]:
                g.issue(key, "missing-operator", f"缺少算子 {meta['operator_id']}")
            if kind == "kernel":
                for tier, entry in meta["tiers"].items():
                    file(key, directory / entry["src"], "tier", tier=tier)
            else:
                file(key, directory / meta["header"], "implementation")
    playbooks = {}
    for name, meta in opts["playbooks"].items():
        key = g.node("playbook", name, "recall", source="optimizations/playbooks/index.json")
        playbooks[meta["_path"]] = key
        file(key, meta["_path"], "playbook")
        references(key, meta)
        for skeleton in meta["match_rules"].get("skeleton_ids", ()):
            optimization(key, "skeleton", skeleton)
    for name, op in registry["operators"].items():
        status, family = op["optimization_status"], op["family"]
        target = g.node("operator", name, "L4", source=op["_path"], family=family, status=status)
        if status not in {"implemented", "backlog"} or family not in {"contract-only", "skeleton", "kernel"}:
            g.issue(target, "invalid-operator", f"未知的算子类别或实现状态: {family}/{status}")
        references(target, op)
        spec = op.get("applicability") or {}
        for pattern in spec.get("requires_patterns", ()):
            g.link("fact:" + pattern, target, "requires_patterns")
        for field in ("requires_operations", "operations", "conflict_operations"):
            for kind in spec.get(field, ()):
                site(kind, target, field)
        # 合同名称只表示期望识别的算法，不能由此推断区域分析器一定能产生该类站点。
        explicit = set(spec.get("operations", ())) | set(spec.get("requires_operations", ()))
        for kind in asset_registry._covered_operations(op) - explicit:
            if kind in sites:
                site(kind, target, "semantic_contract")
            else:
                contract = g.node("contract", kind, "recognition", resolution="runtime")
                g.link(contract, target, "semantic_contract", resolution="runtime")
        for tag in spec.get("requires_isa", ()):
            g.link(g.runtime("isa", tag, "recall"), target, "requires_isa")
        ref = op.get("playbook_ref")
        if ref in playbooks:
            g.link(target, playbooks[ref], "playbook_ref")
        elif ref:
            file(target, ref, "playbook_ref")
        if status == "backlog" and not op.get("optimization_ref"):
            continue
        meta = opts.get(family + "s", {}).get(name)
        if not meta or meta["operator_id"] != name or meta["_dir"] != op.get("optimization_ref"):
            g.issue(target, "missing-optimization", f"实现目录或算子引用不一致: {op.get('optimization_ref')}")
        else:
            optimization(target, family, name)


def build_graph(*, analysis_root=None, registry=None, program=None):
    """复用同一份已编译的模式定义校验目标契约和生成依赖图。"""
    graph, program = build_declarations(analysis_root=analysis_root, program=program)
    try:
        if registry is None:
            registry = asset_registry.load_registry()
        specs = asset_registry.analysis_bindings(program, registry)
        _registry(graph, registry, specs)
        return graph.export()
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"无法构造三库依赖图: {exc}") from exc


def test_targets(graph, subset=None):
    return asset_audit.test_targets(graph, subset, extra_kinds=("primitive", "operator"),
                                    extra_relations=("optimization_ref",))


def attach_cases(graph, inventory):
    asset_audit.attach_cases(graph, inventory, select=test_targets)


class Audit(asset_gaps.Audit):
    """按项目顺序复核源端证据与三库匹配，两个目录的函数必须逐一对应。"""

    checked_reasons = asset_gaps.Audit.checked_reasons | {"pending"}

    def __init__(self, graph, *, examples=False):
        from plan9_binding import registry_digest

        super().__init__(graph, examples=examples)
        path = asset_registry.default_assets_dir() / "maintenance/gaps.json"
        rules, fallback = asset_gaps.policy_entries(asset_gaps.read(path), path, self.categories,
                                                    sources={"pending"}, layers={"L4"})
        self.policy.update(rules)
        self.fallback.update(fallback)
        self.digest = registry_digest()
        self.levels["L4"] = Counter(operations=0, functions=0)
        self.activity = Counter()
        self.current = None

    def project(self, project, status, doc=None):
        self.current = None
        if doc is None:
            return super().project(project, status)
        if doc["assets_sha256"] != self.digest or doc["analysis_assets_sha256"] != self.source_digest:
            raise ValueError(f"{project}: 源端或三库资产摘要不一致")
        directory = Path(doc["analysis_dir"])
        if not directory.is_absolute():
            raise ValueError(f"{project}: 需要源端分析绝对路径")
        index = directory / "index.json"
        if doc["analysis_index_sha256"] != file_digest(index):
            raise ValueError(f"{project}: 源端分析索引已变更")
        source = asset_gaps.read(index)
        if any(doc[key] != source[key] for key in ("engine_sha256", "source_sha256", "build_context", "function_count")):
            raise ValueError(f"{project}: 源文件、构建条件或函数数量不一致")
        rows = {item["directory"]: item for item in source["functions"]}
        if (len(rows) != len(source["functions"]) or len(rows) != doc["function_count"]
                or len(doc["functions"]) != len(rows)
                or {item["directory"] for item in doc["functions"]} != rows.keys()):
            raise ValueError(f"{project}: 源端与匹配目录未逐一对应")
        for item in doc["functions"]:
            original = rows[item["directory"]]
            if (any(item[k] != original[k] for k in ("function_id", "source_sha256", "gaps", "evidence_sha256"))
                    or item["analysis_assets_sha256"] != self.source_digest
                    or item["coverage"]["reachable"] != original["coverage"]["reachable"]):
                raise ValueError(f"{project}: 函数来源或操作数量不一致")
        super().project(project, status, source)
        self.current = project, directory.resolve(), rows

    def inspect(self, project, folder, item):
        if self.current is None or self.current[0] != project:
            raise ValueError(f"{project}: 请先核对项目索引")
        _, directory, rows = self.current
        source = (directory / item["directory"]).resolve()
        fn = item["function_id"]
        if source.parent != directory or source.name != item["directory"]:
            raise ValueError(f"{fn}: 源端明细目录越界或名称不符")
        if item["assets_sha256"] != self.digest or item != asset_gaps.read(folder / "summary.json"):
            raise ValueError(f"{fn}: 匹配摘要或三库版本不一致")
        ops, facts, gaps = super().inspect(project, source, rows[item["directory"]])
        matches = asset_gaps.read(folder / "matches.json")
        valid = {op["id"] for op in ops if not op["gaps"]}
        bound = set()
        for match in matches:
            self.activity["/".join([match["kind"], match.get("recognition", "-"), match["applicability"]])] += 1
            for pending in match.get("pending_bindings", ()):
                self._record(project, fn, "pending", pending["reason"], asset="primitive:" + match["id"],
                             example={"site": pending["site_id"], "operations": pending["operations"]})
            for binding in match["bindings"]:
                ids = set(binding["operations"])
                if not ids or len(ids) != len(binding["operations"]) or bound & ids:
                    raise ValueError(f"{fn}: 重复或空绑定")
                bound.update(ids)
        if item["selected_kernel"]:
            if gaps or bound or not any(m["id"] == item["selected_kernel"] and m["kind"] == "kernel"
                                        and m["applicability"] == "full" for m in matches):
                raise ValueError(f"{fn}: 完整内核缺少适用证据")
            bound = valid
        cov = item["coverage"]
        if (len(bound) != cov["bound"] or not bound <= valid or cov["residual"] != len(ops) - len(bound)
                or cov["highest_level"]["L4"] != len(bound)):
            raise ValueError(f"{fn}: 绑定覆盖不一致")
        self.levels["L4"].update(operations=len(bound), functions=int(bool(bound)))
        return ops, facts, matches, gaps

    def result(self):
        return dict(super().result(), analysis_assets_sha256=self.source_digest, candidates=self.activity)


def project_audit(graph, directory, function):
    return asset_audit.inspect_directory(Audit(graph, examples=True), directory, function)


def main():
    return asset_audit.run_cli(__doc__, build_graph, project_audit, test_targets)


if __name__ == "__main__":
    raise SystemExit(main())
