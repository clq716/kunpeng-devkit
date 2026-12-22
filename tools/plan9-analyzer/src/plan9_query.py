"""编译有限的 JSON 关系查询。资产只能引用固定类型的字段及已注册的谓词。"""

from collections import defaultdict
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path

from plan9_isa import COMPARE_PREDICATES, OPERATIONS
from plan9_relations import ORDER_SCOPES

FIELDS = {
    **dict.fromkeys("src old result base index loaded store lhs rhs src2 src3 cf_in cf_out of_in of_out df_out".split(), "value"),
    **dict.fromkeys("source destination count direction multiplicand product_lo product_hi".split(), "value"),
    **dict.fromkeys("leaf_in subleaf_in out_ax out_bx out_cx out_dx".split(), "value"),
    **dict.fromkeys("zero_branch zero_write merged_store merged_return".split(), "event"),
    **dict.fromkeys("retry_input retry_start retry_branch success_first success_return".split(), "event"),
    "prefix_event": "event", "previous_event": "event", "fp_offset": "number", "fp_end": "number",
    "direct_base": "value", "local_result": "value", "zf_out": "value", "zf_in": "value",
    **dict.fromkeys("constant src_constant old_constant constant_result width write_width lane_bits scale offset source_lane_bits select_bit".split(), "number"),
    "memory": "memory", "event": "event", "predicate": "predicate",
}
_ACCESS = {k: FIELDS[k] for k in "event memory base index offset scale width loaded store result".split()}
_BASE = {**dict.fromkeys(OPERATIONS, FIELDS), "memory-access": _ACCESS}
_MODES = {
    "precedes": ORDER_SCOPES,
    "memory_relation": ("equal", "contains", "overlap", "disjoint"),
    "guarded_by": ("taken", "fallthrough"),
    "value_flow": ("identity", "zero_extended", "sign_extended", "low_bits", "address_offset"),
    "memory_stable": (),
}
COMPARISONS = ("eq", "ne", "lt", "le", "gt", "ge", "in")


@dataclass(frozen=True)
class Step:
    alias: str
    kind: str
    required: tuple
    joins: tuple
    checks: tuple
    uniform_sources: tuple


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    level: str
    steps: tuple
    outputs: tuple
    types: tuple
    source: str = ""
    canonical_id: str = ""
    symmetric: tuple = ()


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


def _read(path):
    doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    keys = {"schema_version", "id", "emits", "match", "where", "emit"}
    if not isinstance(doc, dict) or not (keys <= doc.keys() <= (keys | {"symmetric"})):
        raise ValueError("missing or unknown fields, expected " + str(sorted(keys)))
    if type(doc["schema_version"]) is not int or doc["schema_version"] != 2:
        raise ValueError("expected schema_version 2")
    _name(doc["id"])
    _name(doc["emits"])
    for name, maximum in (("match", 16), ("emit", 32)):
        if not isinstance(doc[name], dict) or not 1 <= len(doc[name]) <= maximum:
            raise ValueError(f"expected 1 to {maximum} fields in {name}")
        for key in doc[name]:
            _name(key)
    if not isinstance(doc["where"], list) or len(doc["where"]) > 64:
        raise ValueError("expected a list of at most 64 relations")
    if "symmetric" in doc:
        sym = doc["symmetric"]
        if not isinstance(sym, list) or not 1 <= len(sym) <= 4:
            raise ValueError("symmetric requires 1 to 4 [alias, field_a, field_b] entries")
        seen_fields = set()
        for item in sym:
            if not isinstance(item, list) or len(item) != 3 or any(not isinstance(s, str) for s in item):
                raise ValueError("each symmetric entry must be [alias, field_a, field_b]")
            alias, field_a, field_b = _name(item[0]), _name(item[1]), _name(item[2])
            if field_a == field_b:
                raise ValueError(f"symmetric fields must differ: {item!r}")
            if (alias, field_a) in seen_fields or (alias, field_b) in seen_fields:
                raise ValueError(f"overlapping symmetric fields on {alias!r}")
            seen_fields.update(((alias, field_a), (alias, field_b)))
    deps = {_name(k) for k in doc["match"].values()} - _BASE.keys()
    for clause in doc["where"]:
        if not isinstance(clause, list) or not clause or not isinstance(clause[0], str):
            raise ValueError("invalid relation")
        if clause[0] == "uniform_source":
            if len(clause) != 5:
                raise ValueError("uniform_source requires value, kind, result field and agreement fields")
            deps.add(_name(clause[2]))
    return doc, deps


def _literal(value, typ):
    if typ == "number" and type(value) is int:
        return value
    if typ == "memory" and value in ("read", "write", "read-write", "prefetch"):
        return value
    if typ == "predicate" and value in COMPARE_PREDICATES:
        return value
    raise ValueError(f"invalid literal type for {typ}: {value!r}")


def _compile(doc, level, schemas, *, source="", canonical_id="", symmetric=()):
    kinds = doc["match"]
    rank = {alias: i for i, alias in enumerate(kinds)}
    needed, joins, checks = defaultdict(set), defaultdict(list), defaultdict(list)
    alternatives = {}

    def ref(text, expected=None):
        if not isinstance(text, str) or not text.startswith("$") or text.count(".") != 1:
            raise ValueError(f"expected $alias.field, got {text!r}")
        alias, key = text[1:].split(".")
        if alias not in kinds or key not in schemas[kinds[alias]]:
            raise ValueError(f"unknown field {text!r}")
        typ = schemas[kinds[alias]][key]
        if expected and expected != typ:
            raise ValueError(f"type error: {text} must be a {expected}, got {typ}")
        needed[alias].add(key)
        return (alias, key), typ

    for op, *args in doc["where"]:
        if op == "sum_eq":
            if len(args) != 3:
                raise ValueError("sum_eq requires three number fields")
            fields = [ref(arg, "number")[0] for arg in args]
            last = max((alias for alias, key in fields), key=rank.get)
            checks[last].append((op, *fields))
            continue
        if op == "uniform_source":
            field, _ = ref(args[0], "value")
            kind, result, same = args[1:]
            schema = schemas[kind]
            if (kind in _BASE or schema.get(_name(result)) != "value" or not isinstance(same, list)
                    or not 1 <= len(same) <= 16 or any(_name(k) not in schema for k in same)
                    or result in same or len(set(same)) != len(same)):
                raise ValueError("invalid uniform_source field or type")
            checks[field[0]].append((op, field, kind, result, tuple(same)))
            continue
        if op not in COMPARISONS and op not in _MODES:
            raise ValueError(f"unknown relation {op!r}")
        if len(args) < 2:
            raise ValueError(f"{op} missing arguments")
        left, typ = ref(args[0])
        right, extra = args[1], args[2:]
        if op in COMPARISONS:
            if extra or (op in ("lt", "le", "gt", "ge") and typ != "number"):
                raise ValueError(f"invalid arguments or type for {op}")
            if op == "in":
                if not isinstance(right, list) or not 1 <= len(right) <= 32:
                    raise ValueError("in requires 1 to 32 literals")
                right = frozenset(_literal(v, typ) for v in right)
            elif isinstance(right, str) and right.startswith("$"):
                right, _ = ref(right, typ)
            else:
                right = _literal(right, typ)
        else:
            required = "value" if op == "value_flow" else "event"
            right, _ = ref(right, required)
            if typ != required:
                raise ValueError(f"type error: {op} requires two {required} fields")
            modes = _MODES[op]
            if modes and (not extra or extra[0] not in modes):
                raise ValueError(f"invalid mode for {op}")
            numeric = op == "value_flow" and extra[0] in ("low_bits", "address_offset")
            if (len(extra) != int(bool(modes)) + int(numeric)
                    or numeric and (type(extra[1]) is not int or extra[0] == "low_bits" and not 1 <= extra[1] <= 64)):
                raise ValueError(f"invalid arguments for {op}")
        later = left[0]
        if isinstance(right, tuple) and right[0] != later:
            early, late = sorted((left, right), key=lambda pair: rank[pair[0]])
            later = late[0]
            if op == "eq":
                joins[later].append((late[1], *early, typ))
                continue
            if op == "memory_relation" and extra == ["equal"]:
                joins[later].append((late[1], *early, "interval"))
            if (op == "value_flow" and left == early) or (op == "guarded_by" and right == early):
                # 候选只用于索引。实际关系仍须对所有路径求证。
                alternatives[later] = (late[1], *early, (op, *extra))
        checks[later].append((op, left, right, *extra))

    outputs, schema = [], {}
    for name, projection in sorted(doc["emit"].items()):
        field, schema[name] = ref(projection)
        outputs.append((name, *field))
    steps = []
    for alias, kind in kinds.items():
        if steps and not any(j[-1] in ("value", "event", "interval") for j in joins[alias]):
            if alias not in alternatives:
                raise ValueError(f"{alias} needs an indexed value, event or address join to an earlier component")
            joins[alias].append(alternatives[alias])
        clauses = tuple(checks[alias])
        uniform_sources = tuple(c[2] for c in clauses if c[0] == "uniform_source")
        steps.append(Step(alias, kind, tuple(sorted(needed[alias])), tuple(joins[alias]), clauses, uniform_sources))
    kind = doc["emits"]
    if schemas.setdefault(kind, schema) != schema:
        raise ValueError(f"inconsistent output schema or type for {kind}")
    return Rule(doc["id"], kind, level, tuple(steps), tuple(outputs), tuple(schema.items()),
                source, canonical_id or doc["id"], symmetric)


def _expand_symmetric(doc, schemas):
    sym = doc.get("symmetric")
    if not sym:
        return [(doc, ())]
    kinds = doc["match"]
    validated = []
    for alias, field_a, field_b in sym:
        if alias not in kinds:
            raise ValueError(f"symmetric alias {alias!r} not in match")
        schema = schemas[kinds[alias]]
        if field_a not in schema or field_b not in schema:
            raise ValueError(f"unknown symmetric field in {alias}: {field_a!r}, {field_b!r}")
        if schema[field_a] != schema[field_b]:
            raise ValueError(f"symmetric field type mismatch in {alias}: {field_a!r} vs {field_b!r}")
        validated.append((alias, field_a, field_b))
    sym_tuple = tuple(validated)
    variants = []
    for mask in range(1 << len(validated)):
        swaps = {}
        for bit, (alias, field_a, field_b) in enumerate(validated):
            if mask & (1 << bit):
                ref_a, ref_b = f"${alias}.{field_a}", f"${alias}.{field_b}"
                swaps[ref_a], swaps[ref_b] = ref_b, ref_a
        if not swaps:
            variants.append((doc, sym_tuple))
            continue
        where = [
            [clause[0], *(swaps.get(arg, arg) if isinstance(arg, str) else arg for arg in clause[1:])]
            for clause in doc["where"]
        ]
        emit = {k: swaps.get(v, v) if isinstance(v, str) else v for k, v in doc["emit"].items()}
        variants.append(({**doc, "id": f"{doc['id']}#sym{mask}", "where": where, "emit": emit}, sym_tuple))
    return variants


def load_patterns(root: Path):
    """按输出类型排序，同一类型的所有生产者必须在消费者之前完成。"""
    producers, graph, levels, ids = defaultdict(list), {}, {}, set()
    for folder, level in (("behaviors", "L2"), ("patterns", "L3")):
        paths = sorted((Path(root) / folder).glob("*.json"))
        if not paths:
            raise ValueError(f"no {folder} JSON assets in {root}")
        for path in paths:
            try:
                doc, deps = _read(path)
                kind = doc["emits"]
                if doc["id"] in ids or kind in _BASE or levels.setdefault(kind, level) != level:
                    raise ValueError("duplicate id, reserved kind or conflicting level")
                if level == "L2" and deps:
                    raise ValueError(f"unknown operation in L2: {sorted(deps)}")
                if level == "L3" and not deps:
                    raise ValueError("L3 requires a behavior or pattern")
                ids.add(doc["id"])
                producers[kind].append((path, doc))
                graph[kind] = sorted(set(graph.get(kind, ())) | deps)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
    for kind, deps in graph.items():
        unknown = set(deps) - producers.keys()
        if unknown:
            raise ValueError(f"{producers[kind][0][0]}: unknown component kinds {sorted(unknown)}")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError(f"cyclic pattern dependencies: {exc.args[1]}") from exc
    schemas, program = dict(_BASE), []
    for kind in order:
        for path, doc in producers[kind]:
            try:
                source = path.relative_to(root).as_posix()
                for variant, sym_tuple in _expand_symmetric(doc, schemas):
                    program.append(_compile(
                        variant, levels[kind], schemas, source=source,
                        canonical_id=doc["id"], symmetric=sym_tuple,
                    ))
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
    return tuple(program)
