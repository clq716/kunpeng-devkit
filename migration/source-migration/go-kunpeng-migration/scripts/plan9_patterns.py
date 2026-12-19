"""执行按类型编译的有限关系查询。每个函数拥有独立索引、证据和工作预算。"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import operator

from plan9_isa import COMPARE_PREDICATES, OPERATIONS
from plan9_provenance import Provenance
from plan9_query import COMPARISONS, FIELDS, load_patterns  # re-export for asset_registry
from plan9_relations import Relations, memory_events

_COMPARE = {name: getattr(operator, name) for name in COMPARISONS if name != "in"}
_COMPARE["in"] = lambda value, options: value in options


def _check_binding(key, spec, fields):
    """单一结果直接返回值 ID。结构体按同名成员绑定，字段均须是可区分的值。"""
    if not isinstance(spec, dict) or set(spec) - {"site_parameters", "input_load_bits"} != {"pattern", "parameters", "result"}:
        raise ValueError(f"invalid analysis_binding: {key}")
    result = spec["result"]
    outputs = [result] if isinstance(result, str) else result
    params, kind = spec["parameters"], spec["pattern"]
    if (not isinstance(params, list) or not params or not isinstance(outputs, list)
            or isinstance(result, list) and not 2 <= len(result) <= 8
            or not all(isinstance(x, str) for x in [*params, *outputs, kind])
            or len(set(params + outputs)) != len(params) + len(outputs)
            or any(fields.get(kind, {}).get(p) != "value" for p in outputs)
            or any(fields[kind].get(p) not in ("value", "number") for p in params)):
        raise ValueError(f"invalid analysis_binding or unknown pattern output: {key}")


def analysis_bindings(program, registry):
    """校验算子引用和原语参数与模式输出的对应关系。"""
    fields = {rule.kind: dict(rule.types) for rule in program}
    bindings = {}
    for name, op in registry["operators"].items():
        missing = set((op.get("applicability") or {}).get("requires_patterns", [])) - fields.keys()
        if missing:
            raise ValueError(f"{name}: unknown behavioral patterns {sorted(missing)}")
    for name, header in registry["atoms"]["primitives"].items():
        for entry in header["functions"]:
            if "analysis_binding" not in entry:
                continue
            key = name + "." + entry["name"]
            spec = entry["analysis_binding"]
            _check_binding(key, spec, fields)
            site_parameters = spec.get("site_parameters", {})
            numbers = {p for p in spec["parameters"] if fields[spec["pattern"]][p] == "number"}
            if (not isinstance(site_parameters, dict) or not site_parameters.keys() <= set(spec["parameters"])
                    or (spec["pattern"] not in entry.get("operations", ()) and numbers != site_parameters.keys())
                    or any(not isinstance(field, str) or field not in entry.get("requires", {}) for field in site_parameters.values())):
                raise ValueError(f"invalid analysis_binding site_parameters: {key}")
            loads = spec.get("input_load_bits", {})
            if (not isinstance(loads, dict) or not loads.keys() <= set(spec["parameters"])
                    or any(fields[spec["pattern"]][p] != "value" or type(bits) is not int
                           or bits not in (8, 16, 32, 64, 128, 256, 512) for p, bits in loads.items())):
                raise ValueError(f"invalid analysis_binding input_load_bits: {key}")
            bindings[key] = spec
    return bindings


@dataclass(frozen=True)
class _Row:
    positions: tuple
    values: dict
    fact: dict | None = None


class _Limit(Exception):
    pass


def _invalid_fields(op, schema=FIELDS):
    for field, typ in schema.items():
        if field not in op:
            continue
        value = op[field]
        if ((typ == "number" and type(value) is not int)
                or (typ == "value" and (not isinstance(value, str) or value in ("", "unknown")))
                or (typ == "memory" and value not in ("read", "write", "read-write", "prefetch"))
                or (typ == "predicate" and value not in COMPARE_PREDICATES)):
            yield field


class _Matcher:
    def __init__(self, budget, function):
        self.remaining = budget
        self.function = function
        self.rows = defaultdict(list)
        self.indexes = {}
        self.results = {}
        self.positions = {}
        self.facts, self.gaps = [], []
        self.emitted = set()
        self.results_by_site = Counter()
        self.relations = None
        self.verdicts = defaultdict(Counter)
        self.unknown = []

    def charge(self):
        if not self.remaining:
            raise _Limit
        self.remaining -= 1

    def charge_evidence(self, size):
        if size > self.remaining:
            self.remaining = 0
            raise _Limit
        self.remaining -= size

    def _register_operation(self, kind, row):
        self.rows[kind].append(row)
        width = row.values.get("width")
        if type(width) is int:
            self.rows[kind, width].append(row)

    def add_operations(self, operations):
        self.ops = []
        # 定义和合流随操作逐个登记，来源索引不必为地址归约再扫描一遍。
        self.provenance = Provenance(self.ops, self.charge, collect=True)
        for pos, op in enumerate(operations):
            self.charge()
            if not isinstance(op, dict) or not all(isinstance(op.get(k), str) and op[k] for k in ("id", "kind", "block")):
                raise ValueError(f"operation {pos}: expected id, kind and block")
            ident, kind = op["id"], op["kind"]
            if ident in self.positions:
                raise ValueError(f"duplicate operation id {ident!r}")
            self.positions[ident] = pos
            invalid = list(_invalid_fields(op))
            if kind not in OPERATIONS and not op.get("lane_effect") and not op.get("gaps"):
                invalid.append("kind")
            if invalid:
                self.gaps.append({"reason": "invalid-operation", "operations": [ident], "invalid_fields": invalid})
                op = dict(op, gaps=["invalid-operation"])
            elif op.get("gaps") or kind in ("opaque", "call"):
                self.gaps.append({"reason": "operation-gap", "operations": [ident]})
            else:
                if kind in OPERATIONS:
                    self._register_operation(kind, _Row((pos,), dict(op, event=ident)))
                for event in op["events"] if "events" in op else memory_events(op):
                    row = _Row((pos,), dict(event, event=ident))
                    self._register_operation("memory-access", row)
            self.ops.append(op)
            self.provenance.collect(op)

    def add_inputs(self, schemas, facts):
        """独立验收仅接收已声明的前置事实，无法绕过类型、证据和预算检查。"""
        seen = set()
        for index, fact in enumerate(facts):
            self.charge()
            if not isinstance(fact, dict):
                raise ValueError(f"expected fact object at {index}")
            ident = fact.get("id", f"input:{index}")
            kind, ids = fact.get("kind"), fact.get("operations")
            if (not isinstance(ident, str) or not ident or ident in seen
                    or not isinstance(kind, str) or kind not in schemas):
                raise ValueError(f"unknown input kind or duplicate fact: {kind} {ident}")
            seen.add(ident)
            if not isinstance(ids, list) or not ids:
                raise ValueError(f"{ident}: missing operation evidence")
            self.charge_evidence(len(ids))
            if (not all(isinstance(oid, str) and oid in self.positions for oid in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError(f"{ident}: invalid operation evidence")
            positions = tuple(self.positions[oid] for oid in ids)
            certainty = fact.get("certainty", "observed")
            if certainty not in ("observed", "unknown"):
                raise ValueError(f"{ident}: invalid certainty")
            if certainty == "unknown" or any(self.ops[pos].get("gaps") or
                                             self.ops[pos]["kind"] in ("opaque", "call") for pos in positions):
                self.gaps.append({"reason": "unproven-input", "fact": ident, "operations": ids})
                continue
            fields, values = schemas[kind], fact.get("bindings")
            if (not isinstance(values, dict) or values.keys() != fields.keys()
                    or any(_invalid_fields(values, fields))
                    or any(values[k] not in ids for k, typ in fields.items() if typ == "event")):
                raise ValueError(f"{ident}: invalid input bindings for {kind}")
            # 输入仅贡献本站证据，不能注入其他站点的来源关系。
            self.rows[kind].append(_Row(positions, values, {"id": ident, "operations": ids}))

    def graph(self):
        if self.relations is None:
            self.relations = Relations(self.ops, self.function, self.charge, self.provenance)
        return self.relations

    def key(self, value, typ):
        # 等址索引与 memory_relation 共用同一归约结果；建索引和查找都经过这里。
        if typ == "interval":
            return self.graph().range(self.positions[value])
        return value

    def index(self, step):
        # 原始操作和访存事件共享同宽索引，保持原顺序和逐项判定。派生事实仍按完整表查询。
        width = None
        if step.kind in OPERATIONS or step.kind == "memory-access":
            width = next((value for op, field, value, *_ in step.checks
                          if op == "eq" and field == (step.alias, "width") and type(value) is int), None)
        rows = self.rows[step.kind] if width is None else self.rows[step.kind, width]
        if not step.joins:
            # 首项顺序扫描，检查与候选枚举共用一次扣费。
            return {(): rows}
        fields = tuple((k, typ) for k, _, _, typ in step.joins)
        cache_key = step.kind, fields, step.required, width
        if cache_key not in self.indexes:
            groups = defaultdict(list)
            for row in rows:
                self.charge()
                if any(row.values.get(k) in (None, "", "unknown") for k in step.required):
                    continue
                if isinstance(fields[-1][1], tuple):
                    field, (op, *args) = fields[-1]
                    key = tuple(row.values[k] for k, _ in fields[:-1])
                    value = row.values[field]
                    candidates = (self.provenance.candidates(value, *args) if op == "value_flow"
                                  else self.graph().guard_candidates(self.positions[value], *args))
                    for source in candidates:
                        self.charge()
                        groups[(*key, source)].append(row)
                    continue
                key = tuple(self.key(row.values[k], typ) for k, typ in fields)
                if None not in key:
                    groups[key].append(row)
            self.indexes[cache_key] = groups
        return self.indexes[cache_key]

    def uniform(self, value, kind, output, same, sources):
        """投影前检查所有到达定义，不能通过先过滤掉不符的来源获得一致性。"""
        status, leaves = self.provenance.leaves(value)
        if status != "proven" or not leaves:
            return "unknown"
        key = kind, output
        if key not in self.results:
            results = defaultdict(list)
            for row in self.rows[kind]:
                self.charge()
                results[row.values[output]].append(row)
            self.results[key] = results
        agreed, evidence = set(), {}
        for leaf in leaves:
            self.charge()
            rows = self.results[key].get(leaf)
            if not rows:
                return "unknown"
            for row in rows:
                self.charge()
                agreed.add(tuple(row.values[k] for k in same))
                evidence[row.fact["id"]] = row.fact
        if len(agreed) != 1:
            return "disproven"
        sources.update(evidence)
        return "proven"

    def check(self, rule, check, chosen, sources):
        op, (alias, field), other, *args = check
        left = chosen[alias].values[field]
        right = chosen[other[0]].values[other[1]] if isinstance(other, tuple) else other
        if op == "sum_eq":
            target, key = args[0]
            return left + right == chosen[target].values[key]
        if op in _COMPARE:
            return _COMPARE[op](left, right)
        if op == "uniform_source":
            self.charge()
            status = self.uniform(left, right, *args, sources)
        elif op == "value_flow":
            self.charge()
            status = self.provenance.value_flow(left, right, *args)
        else:
            # 关系名及其参数在编译期按封闭枚举校验。
            status = getattr(self.graph(), op)(self.positions[left], self.positions[right], *args)
        self.verdicts[op][status] += 1
        if status == "unknown" and len(self.unknown) < 32:
            self.unknown.append({"rule": rule.id, "relation": op, "left": left, "right": right})
        return status == "proven"

    def emit(self, rule, chosen, sources):
        self.charge()
        bindings = {key: chosen[alias].values[field] for key, alias, field in rule.outputs}
        positions = {}
        inherited = set()
        anchors = set()
        for row in chosen.values():
            for index, pos in enumerate(row.positions):
                if index:
                    self.charge()
                positions[pos] = None
            if row.fact:
                self.charge_evidence(len(row.fact.get("sources", ())))
                inherited.update(row.fact.get("sources", ()))
                anchors.update(row.fact.get("source_operations", ()))
        self.charge_evidence(len(sources))
        for fact in sources.values():
            anchors.add(fact["operations"][0])
        ids = [self.ops[i]["id"] for i in positions]
        evidence = sorted(inherited.union(sources))
        key = rule.kind, tuple(positions), tuple(bindings.values()), tuple(evidence)
        if key in self.emitted:
            return
        ident = f"{rule.kind}@{','.join(ids)}"
        ordinal = self.results_by_site[ident]
        self.results_by_site[ident] += 1
        fact = {
            "id": ident if not ordinal else f"{ident}#{ordinal}", "rule": rule.id,
            "level": rule.level, "kind": rule.kind, "operations": ids,
            "block": self.ops[next(iter(positions))]["block"], "bindings": bindings, "certainty": "observed",
        }
        if evidence:
            fact.update(sources=evidence, source_operations=sorted(anchors))
        self.emitted.add(key)
        self.facts.append(fact)
        self.rows[rule.kind].append(_Row(tuple(positions), bindings, fact))

    def candidates(self, step, group, chosen):
        # 同址稳定性要求下，同块的第二个写入一定被首个写入阻断。
        # 只对已按该地址连接、且右端确为写事件的有序组使用此优化。
        if len(group) > 1:
            for op, left, right, *_ in step.checks:
                if (op == "memory_stable" and right[0] == step.alias and left[0] != step.alias
                        and (right[1], *left, "interval") in step.joins):
                    start = self.positions[chosen[left[0]].values[left[1]]]
                    cache = ("writes", id(group), right[1])
                    if cache not in self.indexes:
                        ends = []
                        for row in group:
                            self.charge()
                            pos = self.positions[row.values[right[1]]]
                            if (self.ops[pos].get("memory") != "write" or ends and (
                                    pos <= ends[-1] or self.ops[pos]["block"] != self.ops[ends[0]]["block"])):
                                ends = []
                                break
                            ends.append(pos)
                        self.indexes[cache] = ends
                    ends = self.indexes[cache]
                    if ends and self.ops[start]["block"] == self.ops[ends[0]]["block"]:
                        i = bisect_right(ends, start)
                        return group[i:i + 1]
        return group

    def run(self, rule):
        if (not all(self.rows[step.kind] for step in rule.steps)
                or any(not self.rows[clause[2]] for step in rule.steps for clause in step.checks
                       if clause[0] == "uniform_source")):
            return
        tables = [self.index(step) for step in rule.steps]
        if all(tables):
            self._visit(rule, tables, {}, 0, {})

    def _visit(self, rule, tables, chosen, depth, sources):
        """递归沿用该次查询的表和选项，避免自引用闭包保留整段值流。"""
        if depth == len(rule.steps):
            self.emit(rule, chosen, sources)
            return
        step = rule.steps[depth]
        key = tuple(self.key(chosen[a].values[k], typ) for _, a, k, typ in step.joins)
        group = tables[depth].get(key, ())
        for row in self.candidates(step, group, chosen):
            self.charge()
            if not depth and any(row.values.get(k) in (None, "", "unknown") for k in step.required):
                continue
            chosen[step.alias] = row
            self.charge_evidence(len(sources))
            fresh = sources.copy()
            if all(self.check(rule, clause, chosen, fresh) for clause in step.checks):
                self._visit(rule, tables, chosen, depth + 1, fresh)
            del chosen[step.alias]


def match(program, operations, *, budget=250000, function=None, trace=None):
    """仅输出已证事实。可选 trace 收集谓词求证统计及有限的未知样例。"""
    return _execute(program, operations, budget, function, trace)


def match_rule(program, rule_id, operations, *, facts=(), budget=250000, function=None, trace=None):
    """用固定输入独立执行一条已编译规则。生产匹配入口不接受预置事实。"""
    rule = next((r for r in program if r.id == rule_id), None)
    if rule is None:
        raise ValueError(f"unknown rule: {rule_id}")
    inputs = {s.kind for s in rule.steps}
    inputs.update(c[2] for s in rule.steps for c in s.checks if c[0] == "uniform_source")
    schemas = {r.kind: dict(r.types) for r in program if r.kind in inputs}
    return _execute((rule,), operations, budget, function, trace, schemas, facts)


def _execute(program, operations, budget, function, trace, schemas=None, facts=()):
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a non-negative integer")
    matcher = _Matcher(budget, function)
    current = "operations"
    try:
        matcher.add_operations(operations)
        if schemas is not None:
            current = "inputs"
            matcher.add_inputs(schemas, facts)
        for rule in program:
            current = rule.id
            matcher.run(rule)
    except _Limit:
        matcher.gaps.append({"reason": "budget-exhausted", "kind": current, "budget": budget})
    finally:
        # 两个查询对象持有 matcher.charge 回调。无论正常完成还是预算耗尽都断开反向引用。
        matcher.relations = matcher.provenance = None
    if trace is not None:
        trace.update(budget=budget, spent=budget - matcher.remaining, unknown=matcher.unknown,
                     verdicts={k: dict(v) for k, v in matcher.verdicts.items()})
    return matcher.facts, matcher.gaps
