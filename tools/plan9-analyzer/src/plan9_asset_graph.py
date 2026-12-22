"""从 AMD64 指令、行为和模式声明构造依赖图。边指向使用者，不表示运行时已匹配。"""

from collections import defaultdict
import json
from pathlib import Path

from analyzer_common import ANALYSIS_ASSETS_DIR, ensure_import_paths
import plan9_isa as isa
import plan9_query
import plan9_regions

ensure_import_paths()
import brief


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
    for name, accesses in isa.MEMORY_ORDERING.items():
        g.link(root, "operation:" + name, "memory-ordering", visibility=list(accesses))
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
        traps = isa.TERMINAL_TRAPS.get(op)
        template, ins = declare(op, form, shapes=shapes, **({"traps": list(traps)} if traps else {}))
        if op in isa.ORDERED_STRING_INDICES:
            g.link(ins, "operation:ordered-string-index", "models", controls=sorted(isa.ORDERED_STRING_INDICES[op]))
        for shape, rule, sizes, conditional in rows:
            g.link(ins, "operation:" + rule.operation, "models", **({"resolution": "runtime"} if traps else {}))
            if sizes:
                g.link("architecture:widths", ins, "width")
            if conditional:
                g.link("architecture:conditions", ins, "condition")
            if set(isa.FLAGS).intersection(rule.reads + rule.writes):
                g.link("architecture:flags", ins, "flags")
            if any(k in {"gpr", "gpr-alias"} for k in shape):
                g.link("architecture:register_aliases", template, "operand-class")
            if any(k in {"gpr", "memory", "address-immediate"} for k in shape):
                g.link("architecture:go_register_aliases", template, "operand-class")
            if "memory" in shape:
                g.link("architecture:segment_registers", template, "operand-class")
            if "gpr-alias" in shape:
                g.link("architecture:go_low_bytes", ins, "register-limit")
                g.link("architecture:legacy_high_bytes", ins, "register-limit")
                g.link("architecture:modrm_registers", ins, "register-limit")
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
        if family not in ("gather", "scatter"):
            g.link("architecture:segment_registers", template, "operand-class")
        if op in isa.VECTOR_FORMS["vex_only"]:
            g.link("architecture:legacy_vector_count", ins, "register-limit")
        operation = isa.VECTOR_LANE_ALIASES.get(family, family)
        if operation != family:
            g.link("architecture:vector_lane_aliases", ins, "normalizes")
        elif family in isa.VECTOR_OPERATIONS and op not in isa.VECTOR_FORMS["group_bytes"]:
            g.link("architecture:vector_operations", ins, "normalizes")
            operation = isa.VECTOR_OPERATIONS[family]
        if operation in isa.OPERATIONS:
            g.link(ins, "operation:" + operation, "dynamic-layout", resolution="runtime")
        else:
            g.issue(ins, "runtime-layout", "向量布局需专用分析器判定，未声明可查询的输出操作", "info")
    for name, row in isa._TABLE["raw_forms"].items():
        ident = g.node("raw-form", name, "L1", source="instructions/amd64.json", **row)
        g.link(root, ident, "architecture")
    for op, spec in isa._raw_specs(isa._TABLE["raw_encodings"]):
        g.link("raw-form:" + spec["form"], "opcode:" + op, "decodes",
               **{k: v for k, v in spec.items() if k != "form"})
    for opcode, parts in isa.COUNTER_OUTPUTS.items():
        g.link("opcode:" + opcode, "operation:counter-read", "models", resolution="runtime", parts=parts)
    for opcode, detail in isa.CPU_REGISTER_READS.items():
        probe, selector, leaf, register, bit = isa.CPU_READ_GUARDS[opcode]
        g.link("opcode:" + probe, "opcode:" + opcode, "guard", selector=selector, value=leaf,
               register=register, bit=bit, feature=detail["requires"])
        g.link("opcode:" + opcode, "operation:cpu-register-read", "models", resolution="runtime", contract=detail)
    tls_load = "opcode:" + isa.THREAD_LOCAL_LOAD["opcode"]
    g.link("architecture:thread_local_load", tls_load, "operand-class")
    for role in ("tls-setup", "tls-load"):
        g.link(tls_load, "operation:" + role, "models", resolution="runtime")
    for op, (in_bits, out_bits) in isa.MASK_UNPACK.items():
        _, ins = declare(op, "mask/unpack", in_bits=in_bits, out_bits=out_bits)
        g.link(ins, "operation:mask-unpack", "models")
    prefix = g.node("opcode", isa.REPEAT["prefix"], "L1")
    g.link(root, prefix, "architecture")
    g.link(prefix, "operation:repeat-prefix", "prefix")
    for op, (mode, width, source) in isa.REPEATED.items():
        _, ins = declare(op, "repeat/" + mode, width=width, source_register=source)
        g.link(prefix, ins, "requires-prefix")
        g.link(ins, "operation:repeat-" + mode, "models")
        if mode in isa.SINGLE_STEP_STRING_MODES:
            g.link(ins, "operation:string-" + mode, "models")
        g.link(ins, memory, "may-access", resolution="runtime")
    sys_scope = g.node("scope-rule", "x86-system-primitive", "L1", source="instructions/amd64.json")
    for arch_key in ("system_registers", "segment_registers", "thread_local_load"):
        g.link("architecture:" + arch_key, sys_scope, "scope-input")
    for op in sorted(isa.SYSTEM_PRIMITIVE_OPS | isa.SYSTEM_FLAGS_STACK_OPS
                     | isa.SYSTEM_BARE_BARRIERS | isa.SYSTEM_NONSTANDARD_TLS_OPS):
        code = g.node("opcode", op, "L1")
        g.link(root, code, "architecture")
        g.link(code, sys_scope, "scope-input")


def _patterns(g, program):
    grouped = defaultdict(list)
    for rule in program:
        grouped[getattr(rule, "canonical_id", "") or rule.id].append(rule)
    for canonical, variants in grouped.items():
        first = variants[0]
        extra = {"symmetric": [list(item) for item in first.symmetric]} if getattr(first, "symmetric", ()) else {}
        node = g.node("rule", canonical, first.level, source=first.source, **extra)
        fact = g.node("fact", first.kind, first.level, fields=dict(first.types))
        g.link(node, fact, "emits")
        for idx, step0 in enumerate(first.steps):
            source = ("fact:" if "fact:" + step0.kind in g.nodes else "operation:") + step0.kind
            required = sorted({field for variant in variants for field in variant.steps[idx].required})
            g.link(source, node, "match", alias=step0.alias, fields=required)
        for rule in variants:
            for step in rule.steps:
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
    for key in ("combine", "hash_index_ops", "byte_search_edges", "ascending_index_guards", "countdown_index_guards", "frame_copy_moves"):
        groups[key] = rules[key]
    for name, values in groups.items():
        region = g.node("region-rule", name, "recognition", source="recognition/regions.json",
                        resolution="runtime")
        kind = "opcode" if name in {"byte_search_edges", "ascending_index_guards", "countdown_index_guards", "frame_copy_moves"} else "operation"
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


def build_declarations(*, analysis_root=None, program=None):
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
        graph = _Graph()
        _instructions(graph)
        _patterns(graph, program)
        _recognition(graph, _ROOT)
        return graph, program
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"无法构造资产依赖图: {exc}") from exc


def build_graph(*, analysis_root=None, program=None):
    """导出源端依赖图。下游可在 build_declarations 的返回值上追加声明后统一导出。"""
    graph, _ = build_declarations(analysis_root=analysis_root, program=program)
    return graph.export()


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
