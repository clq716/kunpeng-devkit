"""从阶段 4 已编译的声明构造依赖图。边指向使用者或实现，不表示运行时已匹配。"""

from collections import defaultdict
import json
from pathlib import Path
import sys

import asset_registry
import plan9_isa as isa
import plan9_patterns
import plan9_query
import plan9_regions

_CFG = Path(__file__).resolve().parent / "plan9-cfg"
if str(_CFG) not in sys.path:
    sys.path.insert(0, str(_CFG))

from analysis_report import _declared_sites
import brief


from analyzer_common import ANALYSIS_ASSETS_DIR

_ROOT = ANALYSIS_ASSETS_DIR


class _Graph:
    def __init__(self):
        self.nodes = {}
        self.edges = {}
        self.issues = {}

    def node(self, kind, name, level, **fields):
        if not isinstance(name, str) or not name:
            raise ValueError(f"invalid {kind} name: {name!r}")
        key = f"{kind}:{name}"
        item = dict(id=key, kind=kind, name=name, level=level, **fields)
        if self.nodes.setdefault(key, item) != item:
            raise ValueError(f"conflicting declarations: {key}")
        return key

    def link(self, source, target, relation, **attrs):
        if source not in self.nodes or target not in self.nodes:
            raise ValueError(f"unknown endpoint: {source} -> {target}")
        edge = {"from": source, "to": target, "relation": relation, **attrs}
        self.edges[source, target, relation, json.dumps(attrs, sort_keys=True)] = edge

    def issue(self, node, code, message, severity="error"):
        self.issues[node, code, message] = dict(node=node, code=code, message=message, severity=severity)

    def runtime(self, kind, name, level):
        key = f"{kind}:{name}"
        if key not in self.nodes:
            self.node(kind, name, level, resolution="runtime")
            self.issue(key, "runtime-source", "来源需在运行时核实，静态声明未给出生产者", "info")
        return key

    def export(self):
        graph = {
            "schema_version": 1,
            "nodes": [self.nodes[key] for key in sorted(self.nodes)],
            "edges": [self.edges[key] for key in sorted(self.edges)],
            "diagnostics": [self.issues[key] for key in sorted(self.issues)],
        }
        graph["unconsumed"] = unconsumed(graph)
        return graph


def _instructions(g):
    root = g.node("architecture", "amd64", "L0", source="architecture/amd64.json")
    for key in sorted(isa._ARCH.keys() - {"schema_version", "architecture"}):
        g.link(root, g.node("architecture", key, "L0"), "defines")
    for name in sorted(isa.OPERATIONS):
        g.node("operation", name, "L1")
    memory = g.node("operation", "memory-access", "L1", resolution="runtime")
    forms = defaultdict(list)
    for op, shape, rule, form, sizes, conditional in isa.instruction_shapes():
        forms[op, form].append((shape, rule, sizes, conditional))

    def declare(op, form, **attributes):
        code = g.node("opcode", op, "L1")
        template = g.node("form", form, "L1", source="instructions/amd64.json")
        ins = g.node("instruction", f"{op}/{form}", "L1", **attributes)
        g.link(root, code, "architecture")
        g.link(root, template, "architecture")
        g.link(template, ins, "shape")
        g.link(code, ins, "opcode")
        return template, ins

    for (op, form), rows in forms.items():
        shapes = [dict(operands=list(shape), width=rule.width_bits, write_width=rule.write_width_bits,
                       roles=list(rule.roles), lane_bits=rule.lane_bits) for shape, rule, _, _ in sorted(rows)]
        template, ins = declare(op, form, shapes=shapes)
        for shape, rule, sizes, conditional in rows:
            g.link(ins, "operation:" + rule.operation, "models")
            if sizes:
                g.link("architecture:widths", ins, "width")
            if conditional:
                g.link("architecture:conditions", ins, "condition")
            if set(isa.FLAGS).intersection(rule.reads + rule.writes):
                g.link("architecture:flags", ins, "flags")
            if any(k in {"gpr", "gpr-alias"} for k in shape):
                g.link("architecture:register_aliases", template, "operand-class")
            if any(k in isa._ARCH["vector_widths"] for k in shape):
                for field in ("vector_widths", "vector_count", "vector_unit"):
                    g.link("architecture:" + field, template, "operand-class")
                if rule.legacy_vectors:
                    g.link("architecture:legacy_vector_count", ins, "register-limit")
            if (rule.stack_delta or any(k == "memory" and role in {"read", "write", "read-write"}
                                        for k, role in zip(shape, rule.roles))):
                g.link(ins, memory, "may-access", resolution="runtime")
    for op, (family, layout) in isa.VECTOR_LAYOUTS.items():
        template, ins = declare(op, "vector/" + family, layout=list(layout) if isinstance(layout, tuple) else layout,
                                resolution="runtime")
        for field in ("vector_widths", "vector_count", "vector_unit"):
            g.link("architecture:" + field, template, "operand-class")
        if op in isa.VECTOR_FORMS["vex_only"]:
            g.link("architecture:legacy_vector_count", ins, "register-limit")
        operation = family
        if family in isa.VECTOR_OPERATIONS and op not in isa.VECTOR_FORMS["group_bytes"]:
            g.link("architecture:vector_operations", ins, "normalizes")
            operation = isa.VECTOR_OPERATIONS[family]
        if operation in isa.OPERATIONS:
            g.link(ins, "operation:" + operation, "dynamic-layout", resolution="runtime")
        else:
            g.issue(ins, "runtime-layout", "向量布局需专用分析器判定，未声明可查询的输出操作", "info")
    prefix = g.node("opcode", isa.REPEAT["prefix"], "L1")
    g.link(root, prefix, "architecture")
    g.link(prefix, "operation:repeat-prefix", "prefix")
    for op, (mode, width, source) in isa.REPEATED.items():
        _, ins = declare(op, "repeat/" + mode, width=width, source_register=source)
        g.link(prefix, ins, "requires-prefix")
        g.link(ins, "operation:repeat-" + mode, "models")
        g.link(ins, memory, "may-access", resolution="runtime")


def _patterns(g, program):
    for rule in program:
        node = g.node("rule", rule.id, rule.level, source=rule.source)
        fact = g.node("fact", rule.kind, rule.level, fields=dict(rule.types))
        g.link(node, fact, "emits")
        for step in rule.steps:
            source = ("fact:" if "fact:" + step.kind in g.nodes else "operation:") + step.kind
            g.link(source, node, "match", alias=step.alias, fields=list(step.required))
            # 编译器把跨组件等值条件移入连接索引，其余关系仍由 checks 求证。
            if any(isinstance(join[-1], str) and join[-1] != "interval" for join in step.joins):
                g.link(g.node("predicate", "eq", "relation"), node, "where")
            for check in step.checks:
                key = check[0]
                if key == "uniform_source":
                    _, field, kind, result, agree = check
                    g.link("fact:" + kind, node, key, field=".".join(field), result=result, agree=list(agree))
                mode = {"mode": check[3]} if len(check) > 3 and isinstance(check[3], str) and key != "uniform_source" else {}
                g.link(g.node("predicate", key, "relation"), node, "where", **mode)


def _recognition(g, root):
    rules = plan9_regions._load_rules(root / "recognition/regions.json")
    groups = {"operations." + k: names for k, names in rules["operations"].items()}
    for key in ("combine", "hash_index_ops", "byte_search_edges", "ascending_index_guards"):
        groups[key] = rules[key]
    for name, values in groups.items():
        region = g.node("region-rule", name, "recognition", source="recognition/regions.json",
                        resolution="runtime")
        kind = "opcode" if name in {"byte_search_edges", "ascending_index_guards"} else "operation"
        for value in values:
            g.link(g.runtime(kind, value, "L1"), region, "region-input")
    codes = [item["name"] for item in g.nodes.values() if item["kind"] == "opcode"]
    signals = [*brief.AMD64_IDIOM_RULES, ("bulk_move", brief._BULK_MOVE)]
    for kind, items in (("isa", brief.ISA_OP_RULES), ("signal", signals)):
        for name, signal in items:
            key = g.node(kind, name, "recall", source="recognition/signals.json")
            for opcode in codes:
                if signal.match(opcode):
                    g.link("opcode:" + opcode, key, "signal", resolution="hint")


def _recall(g, target, rules):
    for field, kind in (("isa_tags_any", "isa"), ("exclude_isa_tags", "isa"),
                        ("amd64_signals_any", "signal"), ("opcodes_any", "opcode")):
        for name in rules.get(field, ()):
            name = name.upper() if kind == "opcode" else name
            g.link(g.runtime(kind, name, "recall"), target, field, resolution="hint")


def _registry(g, registry, specs):
    if not registry.get("base_dir"):
        return
    base = Path(registry["base_dir"]).resolve()
    sites = _declared_sites(registry)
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


def build_graph(*, analysis_root=None, registry=None, program=None, target_assets=None):
    """可单独指定 L2/L3 查询根目录。架构、指令和识别表必须与当前引擎加载的版本一致。"""
    root = Path(analysis_root) if analysis_root is not None else _ROOT
    try:
        if program is None:
            program = plan9_query.load_patterns(root)
        if root.resolve() != _ROOT.resolve():
            for folder in ("architecture", "instructions", "recognition"):
                for path in (root / folder).glob("*.json"):
                    if path.read_bytes() != (_ROOT / path.relative_to(root)).read_bytes():
                        raise ValueError(f"声明与当前加载的引擎资产不一致: {path}")
        if registry is None:
            registry = asset_registry.load_registry(target_assets)
        specs = plan9_patterns.analysis_bindings(program, registry)
        graph = _Graph()
        _instructions(graph)
        _patterns(graph, program)
        _recognition(graph, _ROOT)
        _registry(graph, registry, specs)
        return graph.export()
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"无法构造资产依赖图: {exc}") from exc


def unconsumed(graph):
    """没有静态下游的 L1 操作和 L2/L3 输出类型。动态消费者未知时不能据此删除。"""
    used = {edge["from"] for edge in graph["edges"]}
    return sorted(n["id"] for n in graph["nodes"] if n["kind"] in {"operation", "fact"}
                  and n["id"] not in used and n.get("resolution") != "runtime")


def impact(graph, node_id, direction="both", *, transitive=True):
    """分别沿来源和使用方向遍历。双向查询不在途中反转方向，避免混入共享上游的旁支。"""
    if direction not in ("upstream", "downstream", "both"):
        raise ValueError(f"invalid direction {direction!r}")
    if not any(n["id"] == node_id for n in graph["nodes"]):
        raise ValueError(f"unknown node {node_id!r}")
    result = {"schema_version": graph["schema_version"],
              "query": {"node": node_id, "direction": direction, "transitive": transitive}}
    wanted = {node_id}
    for way, src, dst in (("upstream", "to", "from"), ("downstream", "from", "to")):
        seen = set()
        if direction in (way, "both"):
            neighbors = defaultdict(set)
            for edge in graph["edges"]:
                neighbors[edge[src]].add(edge[dst])
            queue = [node_id]
            seen.add(node_id)
            while queue:
                current = queue.pop()
                fresh = neighbors[current] - seen
                seen.update(fresh)
                if transitive:
                    queue.extend(fresh)
        seen.discard(node_id)
        result[way] = sorted(seen)
        wanted.update(seen)
    result.update(nodes=[n for n in graph["nodes"] if n["id"] in wanted],
                  edges=[e for e in graph["edges"] if e["from"] in wanted and e["to"] in wanted],
                  diagnostics=[d for d in graph["diagnostics"] if d["node"] in wanted],
                  unconsumed=[n for n in graph["unconsumed"] if n in wanted])
    return result
