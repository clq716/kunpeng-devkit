"""将声明式局部行为和组合模式编译为按值连接的查询。

每个组件取自同一基本块，按声明顺序出现，不能重叠。组件间至少要有一条
值依赖，地址相同还需依据基址、变址、比例、偏移和宽度逐项判断。匹配只
产生带原始操作 ID 的局部事实，不据此认定整个函数的算法或资产适用性。
"""

import json
from collections import defaultdict
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from plan9_isa import OPERATIONS as _OPERATIONS

_FIELDS = {
    **dict.fromkeys("src old result base index loaded store".split(), "value"),
    **dict.fromkeys("constant old_constant constant_result width write_width scale offset".split(), "number"),
    "memory": "memory",
}


@dataclass(frozen=True)
class _Step:
    alias: str
    kind: str
    attributes: tuple
    required: tuple
    equalities: tuple
    joins: tuple
    no_writes: tuple


@dataclass(frozen=True)
class _Rule:
    kind: str
    level: str
    steps: tuple
    outputs: tuple


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _name(value):
    if not (isinstance(value, str) and value and value.isascii() and value[0].islower()
            and all(ch.islower() or ch.isdigit() or ch in "-_" for ch in value)):
        raise ValueError(f"invalid identifier {value!r}")
    return value


def _fields(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing or extra:
        raise ValueError(f"missing fields {sorted(missing)}, unknown fields {sorted(extra)}")


def _read(path):
    doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    _fields(doc, ("kind", "components", "outputs"), ("relations", "schema_version"))
    version = doc.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("expected schema_version 1")
    _name(doc["kind"])
    if not isinstance(doc["components"], list) or not 1 <= len(doc["components"]) <= 16:
        raise ValueError("expected 1 to 16 ordered components")
    for part in doc["components"]:
        _fields(part, ("as", "kind"), ("attributes",))
        _name(part["as"])
        _name(part["kind"])
        if not isinstance(part.get("attributes", {}), dict):
            raise ValueError("attributes must be a JSON object")
    if not isinstance(doc.get("relations", []), list):
        raise ValueError("relations must be a list")
    if not isinstance(doc["outputs"], dict) or not doc["outputs"]:
        raise ValueError("outputs must be a non-empty JSON object")
    return doc


def _compile(doc, level, schemas):
    parts = doc["components"]
    kinds = {p["as"]: p["kind"] for p in parts}
    if len(kinds) != len(parts):
        raise ValueError("duplicate component alias")
    order = {alias: i for i, alias in enumerate(kinds)}
    required, same, joins, no_writes = (defaultdict(set) for _ in range(4))

    def field(ref, expected=None):
        if not isinstance(ref, str) or ref.count(".") != 1:
            raise ValueError(f"expected component.field, got {ref!r}")
        alias, key = ref.split(".")
        if alias not in kinds or key not in schemas[kinds[alias]]:
            raise ValueError(f"unknown field {ref!r}")
        typ = schemas[kinds[alias]][key]
        if expected and typ != expected:
            raise ValueError(f"{ref} must be a {expected}, got {typ}")
        required[alias].add(key)
        return alias, key

    for link in doc.get("relations", []):
        _fields(link, ("op", "left", "right"))
        op, left, right = link["op"], link["left"], link["right"]
        if op == "no_write_between":
            if _name(left) not in kinds or _name(right) not in kinds or order[left] >= order[right]:
                raise ValueError("no_write_between requires two components in program order")
            no_writes[right].add(left)
        elif op in ("same_value", "same_number"):
            typ = "value" if op == "same_value" else "number"
            (a, x), (b, y) = field(left, typ), field(right, typ)
            if a == b:
                same[a].add((x, y))
            else:
                if order[a] > order[b]:
                    a, x, b, y = b, y, a, x
                joins[b].add((y, a, x))
        else:
            raise ValueError(f"unknown relation {op!r}")

    outputs, schema = [], {}
    for name, ref in sorted(doc["outputs"].items()):
        alias, key = field(ref)
        outputs.append((_name(name), alias, key))
        schema[name] = schemas[kinds[alias]][key]
    steps = []
    for part in parts:
        alias, kind = part["as"], part["kind"]
        if steps and not any(schemas[kind][key] == "value" for key, _, _ in joins[alias]):
            raise ValueError(f"{alias} needs a same_value link to an earlier component")
        attrs = []
        for key, literal in sorted(part.get("attributes", {}).items()):
            typ = schemas[kind].get(key)
            if (typ == "number" and isinstance(literal, dict) and set(literal) == {"min", "max"}
                    and all(type(x) is int for x in literal.values()) and literal["min"] <= literal["max"]):
                attrs.append((key, literal["min"], literal["max"]))
            elif ((typ == "number" and type(literal) is int)
                    or (typ == "memory" and literal in ("read", "write"))):
                attrs.append((key, literal, literal))
            else:
                raise ValueError(f"invalid attribute {alias}.{key}={literal!r}")
        steps.append(_Step(alias, kind, tuple(attrs), tuple(sorted(required[alias])), tuple(sorted(same[alias])),
                           tuple(sorted(joins[alias])), tuple(sorted(no_writes[alias]))))
    schemas[doc["kind"]] = schema
    return _Rule(doc["kind"], level, tuple(steps), tuple(outputs))


def load_patterns(root: Path):
    """从 behaviors 和 patterns 读取 JSON，校验名称、依赖与字段类型，按依赖顺序返回规则。"""
    defs, graph = {}, {}
    for folder, level in (("behaviors", "L2"), ("patterns", "L3")):
        paths = sorted((Path(root) / folder).glob("*.json"))
        if not paths:
            raise ValueError(f"no {folder} JSON assets in {root}")
        for path in paths:
            try:
                doc = _read(path)
                name = doc["kind"]
                if name in defs or name in _OPERATIONS:
                    raise ValueError(f"duplicate kind {name!r}")
                deps = {p["kind"] for p in doc["components"]} - _OPERATIONS
                if level == "L2" and deps:
                    raise ValueError(f"unknown operation in L2: {sorted(deps)}")
                if level == "L3" and not deps:
                    raise ValueError("L3 requires a behavior or pattern component")
                defs[name] = (path, doc, level)
                graph[name] = sorted(deps)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
    for name, deps in graph.items():
        unknown = set(deps) - defs.keys()
        if unknown:
            raise ValueError(f"{defs[name][0]}: unknown component kinds {sorted(unknown)}")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError(f"cyclic pattern dependencies: {exc.args[1]}") from exc
    schemas = dict.fromkeys(_OPERATIONS, _FIELDS)
    rules = []
    for name in order:
        path, doc, level = defs[name]
        try:
            rules.append(_compile(doc, level, schemas))
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return tuple(rules)


def analysis_bindings(program, registry):
    """校验算子引用和原语参数与模式输出的对应关系。"""
    fields = {rule.kind: {key for key, _, _ in rule.outputs} for rule in program}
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
            if (not isinstance(spec, dict) or set(spec) != {"pattern", "parameters", "result"}
                    or not isinstance(spec["parameters"], list) or not spec["parameters"]
                    or not all(isinstance(x, str) for x in [*spec["parameters"], spec["result"], spec["pattern"]])
                    or len(set(spec["parameters"])) != len(spec["parameters"])
                    or spec["result"] in spec["parameters"]
                    or not set(spec["parameters"] + [spec["result"]]) <= fields.get(spec["pattern"], set())):
                raise ValueError(f"invalid analysis_binding or unknown pattern output: {key}")
            bindings[key] = spec
    return bindings


@dataclass(frozen=True)
class _Row:
    block: str
    positions: tuple
    values: dict


class _Limit(Exception):
    pass


def _invalid_fields(op):
    """字段缺失表示当前操作没有这个角色。已有但类型错误的字段不得参与索引。"""
    for field, typ in _FIELDS.items():
        if field not in op:
            continue
        value = op[field]
        if ((typ == "number" and type(value) is not int)
                or (typ == "value" and (not isinstance(value, str) or value in ("", "unknown")))
                or (typ == "memory" and value not in ("read", "write", "read-write", "prefetch"))):
            yield field


class _Matcher:
    """索引键包含基本块、值依赖和可选的写入次数。不同规则共用相同的查询索引。"""

    def __init__(self, budget):
        self.remaining = budget
        self.rows = defaultdict(list)
        self.indexes = {}
        self.writes = [0]
        self.ids = []
        self.facts = []
        self.gaps = []

    def charge(self):
        if not self.remaining:
            raise _Limit
        self.remaining -= 1

    def add_operations(self, operations):
        seen = set()
        for pos, op in enumerate(operations):
            self.charge()
            if not isinstance(op, dict) or not all(isinstance(op.get(key), str) and op[key] for key in ("id", "kind", "block")):
                raise ValueError(f"operation {pos}: expected id, kind and block")
            ident, kind = op["id"], op["kind"]
            if ident in seen:
                raise ValueError(f"duplicate operation id {ident!r}")
            seen.add(ident)
            self.ids.append(ident)
            invalid = list(_invalid_fields(op))
            if kind not in _OPERATIONS and not op.get("lane_effect") and not op.get("gaps"):
                invalid.append("kind")
            barrier = bool(op.get("gaps") or invalid) or kind in ("opaque", "call")
            may_write = op.get("memory") in ("write", "read-write") or any(
                item.get("access") in ("write", "read-write") for item in op.get("accesses", ())
            )
            self.writes.append(self.writes[-1] + int(barrier or may_write))
            if invalid:
                self.gaps.append({"reason": "invalid-operation", "operations": [ident], "invalid_fields": invalid})
            elif barrier:
                self.gaps.append({"reason": "operation-gap", "operations": [ident]})
            elif kind in _OPERATIONS:
                self.rows[kind].append(_Row(op["block"], (pos,), op))

    def index(self, step):
        keys = tuple(field for field, _, _ in step.joins)
        cache_key = (step.kind, keys, step.attributes, step.required, step.equalities, bool(step.no_writes))
        if cache_key in self.indexes:
            return self.indexes[cache_key]
        groups = defaultdict(list)
        for row in self.rows[step.kind]:
            self.charge()
            vals = row.values
            if any(key not in vals or not lo <= vals[key] <= hi for key, lo, hi in step.attributes):
                continue
            if any(vals.get(key) in (None, "", "unknown") for key in step.required):
                continue
            if any(vals[x] != vals[y] for x, y in step.equalities):
                continue
            key = tuple(vals[k] for k in keys)
            if step.no_writes:
                key += (self.writes[row.positions[0]],)
            groups[(row.block if keys else None, key)].append(row)
        self.indexes[cache_key] = groups
        return groups

    def run(self, rule):
        if not all(self.rows[step.kind] for step in rule.steps):
            return
        tables = [self.index(step) for step in rule.steps]
        chosen = {}

        def visit(depth, block, positions):
            if depth == len(rule.steps):
                bindings = {key: chosen[alias].values[field] for key, alias, field in rule.outputs}
                ids = [self.ids[i] for i in positions]
                self.rows[rule.kind].append(_Row(block, positions, bindings))
                self.facts.append({
                    "id": f"{rule.kind}@{','.join(ids)}", "level": rule.level, "kind": rule.kind,
                    "block": block, "bindings": bindings, "operations": ids, "certainty": "observed",
                })
                return
            step = rule.steps[depth]
            key = tuple(chosen[a].values[k] for _, a, k in step.joins)
            if step.no_writes:
                epochs = {self.writes[chosen[a].positions[-1] + 1] for a in step.no_writes}
                if len(epochs) != 1:
                    return
                key += (epochs.pop(),)
            for row in tables[depth].get((block, key), ()):
                self.charge()
                if positions and positions[-1] >= row.positions[0]:
                    continue
                chosen[step.alias] = row
                visit(depth + 1, row.block, positions + row.positions)

        if all(tables):
            visit(0, None, ())


def match(program, operations, *, budget=250000):
    """按单函数运行。已证实的事实、确定不匹配和存在缺口的未决结果分别以命中、无命中、gaps 表示。"""
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a non-negative integer")
    matcher = _Matcher(budget)
    current = "operations"
    try:
        matcher.add_operations(operations)
        for rule in program:
            current = rule.kind
            matcher.run(rule)
    except _Limit:
        matcher.gaps.append({"reason": "budget-exhausted", "kind": current, "budget": budget})
    return matcher.facts, matcher.gaps
