#!/usr/bin/env python3
"""Load and cross-validate the atom, operator and optimization libraries.

The three libraries live under assets/plan9-arm64 as data:

- 原子库 atoms:            atoms/atoms.json (generated from the corpus and FORMS)
- 算子库 operators:        operators/<family>.json (contract + recognition patterns)
- 算子优化库 optimizations: optimizations/kernels.json + optimizations/regions.json

Loading is read-only and never changes matching behavior by itself:
plan9_recognition consumes operator entries, and the existing pipeline keeps the
legacy recognizers as the fallback for families without library entries.
The verification pipeline (obligations, closed regions, protected footprints,
template bindings and encoding checks) stays authoritative and untouched.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "assets" / "plan9-arm64"
PATTERN_KINDS = ("proof", "recall")
PATTERN_SCOPES = ("function", "loop", "chunk")
# A migrated family must keep its templates' region_match.required identical to
# the operator contract: one semantic, one authority.
SCOPE_OF_REGION_KIND = {"function": "function", "loop": "loop", "block": "chunk"}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))



_SCHEMA_PATH = Path(__file__).resolve().parent / "plan9-cfg" / "cpg_schema.json"

_TYPE_CHECK = {
    "object": lambda v: isinstance(v, dict),
    "string": lambda v: isinstance(v, str),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "bool": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
}


def validate_cpg_shape(cpg):
    """Shallow schema gate on the fields scripts actually consume.

    Failures here mean the extractor schema drifted (or a script misread it,
    like tier_select's string-symbol assumption). Catching the mismatch at
    load time keeps the error at the boundary instead of crashing downstream.
    """
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))["types"]

    def check(obj, kind, where):
        fields = schema.get(kind, {})
        for name, expected in fields.items():
            value = obj.get(name)
            if value is None:
                continue  # optional fields (omitempty) and absent probes
            checker = _TYPE_CHECK.get(expected)
            if checker and not checker(value):
                raise ValueError(
                    f"CPG schema mismatch at {where}.{name}: expected {expected}, got {type(value).__name__}"
                )

    for fn in cpg.get("functions", []):
        check(fn, "function", fn.get("id", "?"))
        symbol = fn.get("symbol")
        if isinstance(symbol, dict):
            check(symbol, "asm_symbol", fn.get("id", "?") + ".symbol")
        for block in fn.get("blocks", []):
            for ins in block.get("instructions", []):
                check(ins, "instruction", ins.get("id", "?"))
                for operand in ins.get("operands", []) or []:
                    check(operand, "operand", ins.get("id", "?") + ".operand")
    for host in cpg.get("go_hosts", []):
        check(host, "go_host", host.get("id", "?"))
    return True


def atoms_path(root=ROOT):
    return Path(root) / "atoms" / "atoms.json"


def operators_directory(root=ROOT):
    return Path(root) / "operators"


def load_atoms(root=ROOT):
    """Return the atom library manifest, or None when it has not been exported yet."""
    path = atoms_path(root)
    if not path.exists():
        return None
    data = read(path)
    if data.get("schema_version") != 1 or not isinstance(data.get("corpus"), list):
        raise ValueError("atoms.json must be {schema_version:1, corpus:[...]}")
    ids = set()
    for row in data["corpus"]:
        ident = row.get("id")
        if not isinstance(ident, str) or ident in ids:
            raise ValueError("atom corpus rows need unique non-empty ids: " + repr(ident))
        ids.add(ident)
    return data


def load_operator_library(root=ROOT):
    """Return {family: entry} from operators/*.json; {} when the library is empty."""
    directory = operators_directory(root)
    entries = {}
    if not directory.exists():
        return entries
    for path in sorted(p for p in directory.glob("*.json") if p.name != "registry.json"):
        data = read(path)
        if data.get("schema_version") != 1:
            raise ValueError("operator entry needs schema_version 1: " + path.name)
        ident = data.get("id")
        if not isinstance(ident, str) or not ident or ident in entries:
            raise ValueError("operator entries need unique ids: " + path.name)
        contract = data.get("contract")
        if not isinstance(contract, dict) or not contract:
            raise ValueError("operator entry needs a non-empty contract: " + ident)
        patterns = data.get("recognition", {}).get("patterns")
        if not isinstance(patterns, list) or not patterns:
            raise ValueError("operator entry needs recognition.patterns: " + ident)
        seen = set()
        for pattern in patterns:
            validate_pattern(ident, pattern, seen)
        entries[ident] = data
    return entries


def validate_pattern(family, pattern, seen):
    pid = pattern.get("id")
    if not isinstance(pid, str) or not pid or pid in seen:
        raise ValueError(f"{family}: patterns need unique ids ({pid!r})")
    seen.add(pid)
    if pattern.get("kind") not in PATTERN_KINDS:
        raise ValueError(f"{family}/{pid}: kind must be one of {PATTERN_KINDS}")
    if pattern.get("scope") not in PATTERN_SCOPES:
        raise ValueError(f"{family}/{pid}: scope must be one of {PATTERN_SCOPES}")
    shape = pattern.get("shape")
    if not isinstance(shape, dict) or shape.get("kind") not in ("loop-tail", "chain"):
        raise ValueError(f"{family}/{pid}: shape.kind must be loop-tail or chain")
    if not isinstance(pattern.get("predicates"), list) or not pattern["predicates"]:
        raise ValueError(f"{family}/{pid}: predicates must be a non-empty list")
    facts = pattern.get("facts", {})
    if not isinstance(facts, dict):
        raise ValueError(f"{family}/{pid}: facts must be a mapping")


def implementation_index(root=ROOT):
    """Index optimization-library implementations per operator family.

    Region implementations come from optimizations/regions.json region_match;
    function implementations from optimizations/kernels.json via the legacy
    semantic-family registry.
    """
    registry = read(Path(root) / "operators" / "registry.json")
    families = registry["function_families"]
    index = {}
    for template in read(Path(root) / "optimizations" / "regions.json")["templates"]:
        metadata = template.get("region_match")
        if not metadata:
            continue
        family = metadata["family"]
        index.setdefault(family, {"region": [], "function": [], "contracts": set()})
        index[family]["region"].append(template["id"])
        index[family]["contracts"].add(json.dumps(metadata["required"], sort_keys=True))
    for template in read(Path(root) / "optimizations" / "kernels.json")["templates"]:
        name = template.get("semantic")
        family = families.get(name, name)
        index.setdefault(family, {"region": [], "function": [], "contracts": set()})
        index[family]["function"].append(template["id"])
    for family, item in index.items():
        contracts = item.pop("contracts")
        item["contracts"] = [json.loads(text) for text in sorted(contracts)]
    return index


def contract_variants(index, family):
    return index.get(family, {}).get("contracts", [])


def report(root=ROOT):
    """Cross-validate the three libraries and return an audit summary.

    Raises ValueError on structural errors so that callers (coverage, CLI) can
    fail fast; the returned report is informational and additive.
    """
    atoms = load_atoms(root)
    entries = load_operator_library(root)
    index = implementation_index(root)
    atom_ids = {row["id"] for row in atoms["corpus"]} if atoms else set()

    # Predicate names are defined by the recognition engine; import lazily to
    # keep this module importable without the engine.
    from plan9_recognition import parse_expression, predicate_names, ConstraintError

    known_predicates = predicate_names()
    audit = {"atoms": None, "operators": [], "gaps": []}
    if atoms:
        statuses = {}
        for row in atoms["corpus"]:
            statuses[row["status"]] = statuses.get(row["status"], 0) + 1
        audit["atoms"] = {"corpus_ids": len(atom_ids), "status_counts": statuses}

    for ident, entry in sorted(entries.items()):
        variants = contract_variants(index, ident)
        item = {"id": ident, "patterns": {}, "implementations": {}, "gaps": []}
        for kind in PATTERN_KINDS:
            count = sum(1 for p in entry["recognition"]["patterns"] if p["kind"] == kind)
            item["patterns"][kind] = count
        for scope in PATTERN_SCOPES:
            count = sum(1 for p in entry["recognition"]["patterns"] if p["scope"] == scope)
            item["patterns"][scope] = count
        # Contract authority: every implementation's required facts must equal
        # the operator contract exactly.
        if variants and all(v != entry["contract"] for v in variants):
            item["gaps"].append("contract-diverges-from-templates")
        region_ids = index.get(ident, {}).get("region", [])
        function_ids = index.get(ident, {}).get("function", [])
        isas = []
        for template_id in region_ids + function_ids:
            for isa in ("scalar", "neon", "sve"):
                if template_id.endswith(isa) or f"-{isa}-" in template_id + "-":
                    if isa not in isas:
                        isas.append(isa)
        item["implementations"] = {
            "region_templates": len(region_ids),
            "function_templates": len(function_ids),
            "isas": isas,
        }
        if not region_ids and not function_ids:
            item["gaps"].append("no-implementation")
            audit["gaps"].append({"family": ident, "reason": "no-implementation"})
        if item["patterns"]["proof"] == 0 and item["patterns"]["recall"] == 0:
            item["gaps"].append("no-patterns")
        for pattern in entry["recognition"]["patterns"]:
            for term in _pattern_terms(pattern):
                if term.startswith("@atom:"):
                    corpus = term.split(":", 2)[1]
                    if corpus not in atom_ids:
                        raise ValueError(f"{ident}/{pattern['id']}: unknown atom corpus {corpus}")
            for name in pattern["predicates"]:
                predicate = name.split(":", 1)[0]
                if predicate not in known_predicates:
                    raise ValueError(f"{ident}/{pattern['id']}: unknown predicate {predicate}")
            declared_op_classes = set(entry.get("op_classes") or {})
            for spec in _pattern_specs(pattern):
                if spec.get("op_class") and spec["op_class"] not in declared_op_classes:
                    raise ValueError(f"{ident}/{pattern['id']}: unknown op_class {spec['op_class']}")
            for text in pattern.get("constraints", []):
                try:
                    parse_expression(text)
                except ConstraintError as error:
                    raise ValueError(f"{ident}/{pattern['id']}: bad constraint {text!r}: {error}") from None
            declared_vars = set((pattern.get("variables") or {}))
            for tparam, var in (pattern.get("carried") or {}).items():
                if var not in declared_vars:
                    raise ValueError(f"{ident}/{pattern['id']}: carried var {var} is not a declared variable")
            for key, text in (pattern.get("derives") or {}).items():
                try:
                    parse_expression(text)
                except ConstraintError as error:
                    raise ValueError(f"{ident}/{pattern['id']}: bad derives {key}={text!r}: {error}") from None
        _validate_consumes(root, entries, index)
        audit["operators"].append(item)
    legacy = sorted(set(index) - set(entries))
    audit["legacy_families"] = legacy
    return audit


def _pattern_terms(pattern):
    shape = pattern.get("shape", {})
    nodes = shape.get("nodes", [])
    tail = shape.get("tail", [])
    body = shape.get("body", [])
    repeat = (shape.get("body_repeat") or {}).get("nodes", [])
    for spec in [*nodes, *tail, *body, *repeat]:
        term = spec.get("term") or spec.get("op")
        if isinstance(term, str):
            yield term


def _pattern_specs(pattern):
    shape = pattern.get("shape", {})
    nodes = shape.get("nodes", [])
    tail = shape.get("tail", [])
    body = shape.get("body", [])
    repeat = (shape.get("body_repeat") or {}).get("nodes", [])
    yield from [*nodes, *tail, *body, *repeat]


def _validate_consumes(root, entries, index):
    """Consumes declarations must close over operator derives and template parameters."""
    parameters_by_id = {}
    for template in read(Path(root) / "optimizations" / "regions.json")["templates"]:
        consumes = template.get("consumes")
        if not consumes:
            continue
        family = (template.get("region_match") or {}).get("family")
        parameters_by_id[template["id"]] = (
            template.get("parameters", {}),
            family,
            consumes,
        )
    for template_id, (parameters, family, consumes) in parameters_by_id.items():
        entry = entries.get(family)
        derives_keys = set()
        if entry:
            for pattern in entry["recognition"]["patterns"]:
                derives_keys.update((pattern.get("derives") or {}).keys())
        for param, source in consumes.items():
            if param not in parameters:
                raise ValueError(f"{template_id}: consumed {param} is not a template parameter")
            if not isinstance(source, str) or not source.startswith("derives."):
                raise ValueError(f"{template_id}: consumes source for {param} must be derives.<key>")
            key = source[len("derives."):]
            if family not in entries:
                raise ValueError(f"{template_id}: consumes derives for family {family} without an operator entry")
            if derives_keys and key not in derives_keys:
                raise ValueError(f"{template_id}: {family} derives lack the consumed key {key}")
