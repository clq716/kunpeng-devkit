#!/usr/bin/env python3
"""Declarative recognition engine over the operator library.

The engine consumes operators/<family>.json entries and yields proposals
in exactly the schema the legacy recognizers produce, so the existing pipeline
(build_match, resolve, compute_body, template binding) is unchanged. Matching
here is candidate discovery plus structural proof of the declared shape only:
admission still belongs to the verification pipeline (obligations, closed
regions, protected footprints, template bindings, encoding checks).

Pattern tiers:
- proof patterns bind the complete control shape and run strong predicates, so
  the proposal carries the same requirements as the hand-written recognizer.
- recall patterns prove only the declared value chain; the proposal stays
  pending with graph-observable-result, fact.* and host-binding obligations,
  mirroring what the anchor scan produces for the same region.

Shapes:
- loop-tail: a single-block loop whose instruction list is an exact body
  followed by an exact latch tail, matched from the end.
- chain: named nodes anywhere in the region, consecutive nodes connected by a
  reaching-def edge (optionally naming the value).
"""

import re

from plan9_operators_patterns import expression, memory_accesses
from plan9_operators_recognize import REG, argv

COMPARISON_OPS = {"CMPB", "CMPL", "CMPQ", "TESTB", "TESTL", "TESTQ"}
X86_FLAGS = frozenset(("CF", "OF", "SF", "ZF", "PF", "AF", "DF"))


def unit(reg):
    """Fold an 8-bit register alias onto its 64-bit name, like the recognizers do."""
    return reg[0] + "X" if re.fullmatch(r"[ABCD][LH]", reg) else reg


# --- predicates ---------------------------------------------------------------
# Each predicate receives a context with: fn, region, code (region instructions),
# bound_ids (instruction ids bound to pattern nodes), bound (value bindings),
# contract, flow, pointer_writes, arch. Names with arguments are written
# "name:arg1,arg2" in the pattern and split before dispatch.

PREDICATES = {}


def predicate(name):
    def register(fn):
        PREDICATES[name] = fn
        return fn

    return register


def predicate_names():
    return frozenset(PREDICATES)


def region_closed(fn, blocks):
    reached = set(fn["reachable_blocks"])
    if not blocks <= reached:
        return False
    for edge in fn["edges"]:
        if edge["from"] in blocks and (
            edge.get("unresolved_reason") or edge["kind"] in {"call", "trap", "unresolved"}
        ):
            return False
    return True


@predicate("closed_region")
def _closed_region(ctx):
    return region_closed(ctx["fn"], set(ctx["region"]["blocks"]))


@predicate("no_unresolved_gaps")
def _no_unresolved_gaps(ctx):
    if ctx["region"].get("gaps"):
        return False
    return all(not ins.get("gaps") for ins in ctx["code"])


@predicate("no_forbidden_effects")
def _no_forbidden_effects(ctx):
    # Deferred import: plan9_operators owns the authoritative effect rules and
    # imports this module at startup.
    from plan9_operators import contradiction

    return contradiction(ctx["code"], {"required": dict(ctx["contract"])}, ctx["arch"]) is None


@predicate("isolated_control_regs")
def _isolated_control_regs(ctx, names):
    control = {unit(ctx["bound"].get(name, "")) for name in names.split(",")}
    for ins in ctx["code"]:
        if ins["id"] in ctx["bound_ids"] or ins["op"] in ("CMPB", "CMPL"):
            continue
        args = argv(ins)
        if not args:
            continue
        if unit(args[-1]) in control:
            return False
    return True


@predicate("no_gc_pointer_writes")
def _no_gc_pointer_writes(ctx):
    return all(ins["id"] not in ctx["pointer_writes"] for ins in ctx["code"])


# --- pattern compilation ------------------------------------------------------
#
# Parameter model: patterns declare shape variables (matched from the source),
# constraints over them (checked after matching), and derives (generation
# parameters evaluated for the optimization library). Contract facts stay in
# "contract" and flow to the verification pipeline unchanged.


class ConstraintError(ValueError):
    """A constraint or expression cannot be evaluated against the binding."""


_TOKEN = re.compile(r"\s*(==|!=|[()+\-*/,]|\d+|[A-Za-z_]\w*)")


def tokenize(text):
    position, tokens = 0, []
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None:
            if text[position].isspace():
                position += 1
                continue
            raise ConstraintError(f"bad constraint syntax at {text[position:]!r}")
        tokens.append(match[1])
        position = match.end()
    return tokens


class _Parser:
    """Recursive descent for: cmp := distinct(...) | expr (('=='|'!=') expr)?"""

    def __init__(self, tokens):
        self.tokens, self.position = tokens, 0

    def peek(self):
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self, expected=None):
        token = self.peek()
        if token is None or (expected is not None and token != expected):
            raise ConstraintError(f"expected {expected!r}, found {token!r}")
        self.position += 1
        return token

    def factor(self):
        token = self.take()
        if token == "(":
            inner = self.expr()
            self.take(")")
            return inner
        if token == "-":
            return ("neg", self.factor())
        if token.isdigit():
            return ("num", int(token))
        if re.fullmatch(r"[A-Za-z_]\w*", token):
            return ("var", token)
        raise ConstraintError(f"unexpected token {token!r}")

    def term(self):
        node = self.factor()
        while self.peek() in ("*", "/"):
            op = self.take()
            node = (op, node, self.factor())
        return node

    def expr(self):
        node = self.term()
        while self.peek() in ("+", "-"):
            op = self.take()
            node = (op, node, self.term())
        return node

    def arguments(self):
        self.take("(")
        names = [self.take()]
        while self.peek() == ",":
            self.take(",")
            names.append(self.take())
        self.take(")")
        return names

    def comparison(self):
        if self.peek() == "distinct":
            self.take()
            return ("distinct", self.arguments())
        if self.peek() == "distinct_from":
            self.take()
            names = self.arguments()
            if len(names) < 2:
                raise ConstraintError("distinct_from needs a head and at least one tail")
            return ("distinct_from", names[0], names[1:])
        left = self.expr()
        if self.peek() in ("==", "!="):
            op = self.take()
            return (op, left, self.expr())
        return left


def parse_expression(text):
    parser = _Parser(tokenize(text))
    tree = parser.comparison()
    if parser.peek() is not None:
        raise ConstraintError(f"trailing tokens in {text!r}")
    return tree


def evaluate(tree, env):
    """Evaluate a parsed expression; ValueError/ZeroDivisionError on bad bindings."""
    head = tree[0]
    if head == "num":
        return tree[1]
    if head == "neg":
        return -evaluate(tree[1], env)
    if head == "var":
        if tree[1] not in env:
            raise ConstraintError(f"unbound variable {tree[1]}")
        return env[tree[1]]
    if head == "distinct":
        values = []
        for name in tree[1]:
            if name not in env:
                raise ConstraintError(f"unbound variable {name}")
            values.append(env[name])
        return len(set(values)) == len(values)
    if head == "distinct_from":
        if tree[1] not in env:
            raise ConstraintError(f"unbound variable {tree[1]}")
        first = env[tree[1]]
        rest = []
        for name in tree[2]:
            if name not in env:
                raise ConstraintError(f"unbound variable {name}")
            rest.append(env[name])
        return all(first != v for v in rest)
    if head in ("+", "-", "*", "/"):
        left, right = evaluate(tree[1], env), evaluate(tree[2], env)
        if not all(isinstance(v, int) for v in (left, right)):
            raise ConstraintError(f"arithmetic on non-integer {left!r}, {right!r}")
        if head == "+":
            return left + right
        if head == "-":
            return left - right
        if head == "*":
            return left * right
        if right == 0:
            raise ConstraintError("division by zero")
        return left // right
    if head == "==":
        return evaluate(tree[1], env) == evaluate(tree[2], env)
    if head == "!=":
        return evaluate(tree[1], env) != evaluate(tree[2], env)
    raise ConstraintError(f"unknown expression node {head}")


def evaluate_constraint(tree, env):
    """True/False on comparable bindings; ConstraintError propagates to the caller."""
    return bool(evaluate(tree, env))


class NodeSpec:
    __slots__ = ("node", "op", "op_class", "memory", "args", "writes", "imm", "disp")

    def __init__(self, raw):
        self.node = raw["node"]
        self.op_class = raw.get("op_class")
        if "op" not in raw and self.op_class is None:
            raise ValueError(f"node {self.node} needs op or op_class")
        self.op = expression(raw["op"]) if raw.get("op") is not None else None
        self.memory = dict(raw.get("memory")) if raw.get("memory") else None
        self.disp = None
        if self.memory is not None and "disp" in self.memory:
            declared = self.memory.pop("disp")
            if isinstance(declared, int):
                self.disp = declared
            else:
                # {{k}} is the repetition counter placeholder; rewrite to the
                # plain identifier so the expression parser can bind it.
                self.disp = parse_expression(declared.replace("{{k}}", "k"))
        self.args = {int(k): v for k, v in (raw.get("args") or {}).items()}
        self.writes = raw.get("writes") or []
        self.imm = raw.get("imm")

    def opcode(self, op_classes):
        if self.op_class is not None:
            source = (op_classes or {}).get(self.op_class)
            if source is None:
                raise ValueError(f"node {self.node} references unknown op_class {self.op_class}")
            return expression("|".join(source.split()))
        return self.op


class RepeatSpec:
    __slots__ = ("times", "low", "high", "nodes", "phases", "positions", "low_p", "high_p")

    def __init__(self, raw):
        self.times = raw.get("times")
        low, high = raw.get("range", [1, 8])
        self.low, self.high = int(low), int(high)
        self.nodes = [NodeSpec(item) for item in raw.get("nodes", [])]
        self.phases = None
        if "phases" in raw:
            # Phased pipelined unroll: per loop body the phases are emitted in
            # sequence (e.g. all key loads, then hash/mask, then store/advance),
            # each phase repeated `positions` times.
            self.phases = [
                [NodeSpec(item) for item in (phase["nodes"] if isinstance(phase, dict) else phase)]
                for phase in raw["phases"]
            ]
            self.positions = raw.get("positions")
            low_p, high_p = raw.get("range_p", [1, 16])
            self.low_p, self.high_p = int(low_p), int(high_p)
            if self.nodes:
                raise ValueError("body_repeat cannot declare both nodes and phases")
            if not self.phases:
                raise ValueError("phased body_repeat needs a non-empty phases list")


class Shape:
    __slots__ = ("kind", "single_block", "tail", "body", "body_repeat", "nodes", "edges")

    def __init__(self, raw):
        self.kind = raw["kind"]
        self.single_block = bool(raw.get("single_block"))
        self.tail = [NodeSpec(item) for item in raw.get("tail", [])]
        self.body = [NodeSpec(item) for item in raw.get("body", [])]
        repeat = raw.get("body_repeat")
        self.body_repeat = RepeatSpec(repeat) if repeat else None
        if self.body and self.body_repeat:
            raise ValueError("shape cannot declare both body and body_repeat")
        self.nodes = [NodeSpec(item) for item in raw.get("nodes", [])]
        self.edges = [
            (edge[0], edge[1], edge[2] if len(edge) > 2 else None) for edge in raw.get("edges", [])
        ]


class Pattern:
    __slots__ = (
        "id", "kind", "scope", "shape", "predicates", "facts", "requirements", "comment",
        "variables", "constraints", "derives", "repeat_names", "carried",
    )

    def __init__(self, family, raw, op_classes=None):
        self.id = f"{family}/{raw['id']}"
        self.kind = raw["kind"]
        self.scope = raw["scope"]
        self.shape = Shape(raw["shape"])
        self.predicates = []
        for name in raw["predicates"]:
            head, _, args = name.partition(":")
            self.predicates.append((head, args))
        self.facts = raw.get("facts") or {}
        self.requirements = raw.get("requirements")
        self.comment = raw.get("comment", "")
        self.variables = raw.get("variables") or {}
        for name, spec in self.variables.items():
            if "const" in spec and "domain" in spec:
                raise ValueError(f"{self.id}: variable {name} cannot be both const and domain")
            if "const" not in spec and spec.get("domain") not in ("gpr64", "imm", "int"):
                raise ValueError(f"{self.id}: variable {name} needs const or a known domain")
        self.constraints = [parse_expression(text) for text in raw.get("constraints", [])]
        self.derives = {key: parse_expression(text) for key, text in (raw.get("derives") or {}).items()}
        self.carried = raw.get("carried") or {}
        self.repeat_names = set()
        if self.shape.body_repeat:
            self.repeat_names = {spec.node for spec in self.shape.body_repeat.nodes} | {self.shape.body_repeat.times}
        # Resolve op_class references against the operator entry now, failing fast.
        repeat = self.shape.body_repeat.nodes if self.shape.body_repeat else []
        if self.shape.body_repeat and self.shape.body_repeat.phases:
            repeat = [spec for phase in self.shape.body_repeat.phases for spec in phase]
        for spec in self.shape.tail + self.shape.body + repeat + self.shape.nodes:
            spec.op = spec.opcode(op_classes)


class CompiledOperator:
    __slots__ = ("family", "contract", "patterns", "op_classes")

    def __init__(self, entry):
        self.family = entry["id"]
        self.contract = entry["contract"]
        self.op_classes = entry.get("op_classes") or {}
        self.patterns = [Pattern(self.family, raw, self.op_classes) for raw in entry["recognition"]["patterns"]]


def _match_memory(spec, ins, bound):
    """Return the address AST satisfying the memory clause, plus new bindings.

    `disp` verification is deferred (see _match_node): offset expressions may
    reference variables that later nodes in the same repetition unit bind.
    """
    new = {}
    for effect, address in memory_accesses(ins):
        if address.get("kind") != "memory":
            continue
        width_spec = spec.get("width_bits")
        if isinstance(width_spec, dict) and "bind" in width_spec:
            # Bindable access width: the source instruction decides the value.
            width = effect.get("width_bits")
            if not isinstance(width, int):
                continue
            bind_name = width_spec["bind"]
            if bind_name in bound:
                if bound[bind_name] != width:
                    continue
            else:
                new[bind_name] = width
        elif width_spec is not None and effect.get("width_bits") != width_spec:
            continue
        if spec.get("access") and effect.get("access") != spec["access"]:
            continue
        if spec.get("scale") is not None and address.get("scale") != spec["scale"]:
            continue
        ok = True
        for key in ("base", "index"):
            want = spec.get(key)
            if not want:
                continue
            got = address.get(key)
            if not isinstance(got, str):
                ok = False
                break
            if want in bound:
                if bound[want] != got:
                    ok = False
                    break
            else:
                new[want] = got
        if ok:
            return address, new
    return None, None


def _match_node(spec, ins, bound, k=None, deferred=None):
    """Match one instruction against a node spec; return new bindings or None.

    Offset expressions (spec.disp) are registered as deferred checks: their
    variables may be bound by later nodes of the same repetition unit.
    """
    if not isinstance(ins.get("op"), str) or not spec.op.fullmatch(ins["op"]):
        return None
    new = {}
    address = None
    if spec.memory is not None:
        address, memory_new = _match_memory(spec.memory, ins, bound)
        if address is None:
            return None
        new.update(memory_new)
        if spec.disp is not None and deferred is not None:
            deferred.append((spec.disp, address, dict(bound), k))
    values = argv(ins)
    if spec.imm is not None:
        bind = spec.imm.get("bind")
        found = next((text for text in values if text.startswith("$")), None)
        if found is not None:
            try:
                value = int(found[1:], 0)
            except ValueError:
                return None
            if bind:
                if bind in bound:
                    if bound[bind] != value:
                        return None
                else:
                    new[bind] = value
        elif "absent_value" not in spec.imm:
            return None
        else:
            absent = spec.imm["absent_value"]
            if bind:
                if bind in bound:
                    if bound[bind] != absent:
                        return None
                else:
                    new[bind] = absent
    for pos, name in sorted(spec.args.items(), key=lambda item: (item[0] < 0, item[0])):
        actual = pos if pos >= 0 else len(values) + pos
        if not 0 <= actual < len(values):
            return None
        got = values[actual]
        if name in bound:
            if bound[name] != got:
                return None
        else:
            new[name] = got
    for name in spec.writes:
        target = bound.get(name, new.get(name))
        if target is None or unit(target) not in {unit(v) for v in ins.get("writes", [])}:
            return None
    return new, address


def _verify_pair(src, dst, explicit, flow):
    if src is None or dst is None or src["id"] == dst["id"]:
        return False
    if explicit:
        candidates = [explicit]
    else:
        # Inferred data edges exclude the x86 flags: they are architectural
        # noise on every arithmetic op, not the value the edge carries.
        overlap = set(src.get("writes", [])) & set(dst.get("reads", [])) - X86_FLAGS
        candidates = sorted(overlap)
    if len(candidates) != 1:
        return False
    value = candidates[0]
    return (
        value in src.get("writes", [])
        and value in dst.get("reads", [])
        and flow.defs(dst["id"], value) == {src["id"]}
    )


def _verify_edge(edge, by_node, flow):
    producer, consumer, explicit = edge
    return _verify_pair(by_node.get(producer), by_node.get(consumer), explicit, flow)


def _match_loop_tail(shape, code, bound, flow):
    """Match an exact body (or a repeated body unit) followed by an exact latch tail."""
    tail = shape.tail
    if len(code) < len(tail):
        return None
    bound = dict(bound)
    by_node, by_address = {}, {}
    deferred = []
    for spec, ins in zip(tail, code[len(code) - len(tail):]):
        result = _match_node(spec, ins, bound, None, deferred)
        if result is None:
            return None
        new, address = result
        bound.update(new)
        by_node[spec.node] = ins
        if address is not None:
            by_address[spec.node] = address
    remaining = code[: len(code) - len(tail)]
    repetitions = []
    if shape.body_repeat is not None and shape.body_repeat.phases is not None:
        # Phased pipelined unroll: one loop body covers `positions` elements
        # emitted as sequential phases (loads, then operate, then store).
        repeat = shape.body_repeat
        units_per_pos = sum(len(phase) for phase in repeat.phases)
        positions = len(remaining) // units_per_pos
        if positions * units_per_pos != len(remaining) or not repeat.low_p <= positions <= repeat.high_p:
            return None
        if repeat.positions in bound and bound[repeat.positions] != positions:
            return None
        bound[repeat.positions] = positions
        node_stream = {}
        cursor = 0
        global_pos = 0
        for phase in repeat.phases:
            for i in range(positions):
                rep_env = dict(bound)
                rep_env["i"] = i
                rep_env["p"] = global_pos
                rep_nodes = {}
                for spec, ins in zip(phase, remaining[cursor:cursor + len(phase)]):
                    result = _match_node(spec, ins, rep_env, global_pos, deferred)
                    if result is None:
                        return None
                    new, address = result
                    rep_env.update(new)
                    bound.update(new)
                    rep_nodes[spec.node] = ins
                    by_node[spec.node] = ins
                    node_stream.setdefault(spec.node, []).append(ins)
                    if address is not None:
                        by_address[spec.node] = address
                    cursor += 1
                repetitions.append((rep_env, rep_nodes))
                global_pos += 1
        for head, consumer, explicit in shape.edges:
            heads, consumers = node_stream.get(head, []), node_stream.get(consumer, [])
            if len(heads) != len(consumers) or not heads:
                return None
            for src_ins, dst_ins in zip(heads, consumers):
                if not _verify_pair(src_ins, dst_ins, explicit, flow):
                    return None
    elif shape.body_repeat is not None:
        repeat = shape.body_repeat
        unit_len = len(repeat.nodes)
        if unit_len == 0:
            return None
        times = len(remaining) // unit_len
        if times * unit_len != len(remaining) or not repeat.low <= times <= repeat.high:
            return None
        if repeat.times in bound and bound[repeat.times] != times:
            return None
        bound[repeat.times] = times
        for k in range(times):
            rep_env = dict(bound)
            rep_nodes = {}
            for spec, ins in zip(repeat.nodes, remaining[k * unit_len:(k + 1) * unit_len]):
                result = _match_node(spec, ins, rep_env, k, deferred)
                if result is None:
                    return None
                new, address = result
                rep_env.update(new)
                bound.update(new)
                rep_nodes[spec.node] = ins
                by_node[spec.node] = ins
                if address is not None:
                    by_address[spec.node] = address
            repetitions.append((rep_env, rep_nodes))
    else:
        if len(remaining) != len(shape.body):
            return None
        for spec, ins in zip(shape.body, remaining):
            result = _match_node(spec, ins, bound, None, deferred)
            if result is None:
                return None
            new, address = result
            bound.update(new)
            by_node[spec.node] = ins
            if address is not None:
                by_address[spec.node] = address
    # Deferred offset checks: every disp expression is evaluated against the
    # completed binding (stride/times are bound by the latch by now).
    for expr, address, env, k in deferred:
        try:
            expected = evaluate(expr, {**env, **bound, "k": k})
        except ConstraintError:
            return None
        actual = address.get("offset")
        if not isinstance(actual, int):
            actual = 0
        if not isinstance(expected, int) or actual != expected:
            return None
    repeat_names = {spec.node for spec in shape.body_repeat.nodes} if shape.body_repeat else set()
    for edge in shape.edges:
        head, consumer = edge[0], edge[1]
        if shape.body_repeat is not None and head in repeat_names and consumer in repeat_names:
            for _, rep_nodes in repetitions:
                if not _verify_edge(edge, rep_nodes, flow):
                    return None
        elif not _verify_edge(edge, by_node, flow):
            return None
    return bound, by_node, by_address, repetitions


def _match_chain(shape, code, flow, bound=None):
    """Bind the chain nodes in code order; verify each edge as soon as both of
    its endpoints are bound, so edges may span non-adjacent nodes."""
    if not shape.nodes:
        return None
    first = shape.nodes[0]
    start_env = dict(bound or {})
    for start, ins in enumerate(code):
        bound, by_node, by_address = dict(start_env), {}, {}
        result = _match_node(first, ins, bound, None, [])
        if result is None:
            continue
        new, address = result
        bound.update(new)
        by_node[first.node] = ins
        if address is not None:
            by_address[first.node] = address
        cursor = start
        matched = True
        pending = list(range(len(shape.edges)))
        for spec in shape.nodes[1:]:
            found = None
            for j in range(cursor + 1, len(code)):
                trial_bound, trial_by, trial_addr = dict(bound), dict(by_node), dict(by_address)
                result = _match_node(spec, code[j], trial_bound, None, [])
                if result is None:
                    continue
                new, address = result
                trial_bound.update(new)
                trial_by[spec.node] = code[j]
                if address is not None:
                    trial_addr[spec.node] = address
                still_pending = []
                ok = True
                for index in pending:
                    edge = shape.edges[index]
                    if edge[0] in trial_by and edge[1] in trial_by:
                        if not _verify_edge(edge, trial_by, flow):
                            ok = False
                            break
                    else:
                        still_pending.append(index)
                if not ok:
                    continue
                found = (j, trial_bound, trial_by, trial_addr, still_pending)
                break
            if found is None:
                matched = False
                break
            cursor, bound, by_node, by_address, pending = found
        if matched and not pending:
            return bound, by_node, by_address, []
    return None


def _derive_facts(spec_facts, bound, by_node, by_address):
    facts = {}
    for key, rule in spec_facts.items():
        if not isinstance(rule, dict):
            facts[key] = rule
            continue
        node = rule.get("node")
        if "arg" in rule:
            values = argv(by_node[node])
            pos = rule["arg"]
            if pos < len(values):
                facts[key] = values[pos]
        elif rule.get("field") and node in by_address:
            facts[key] = by_address[node].get(rule["field"])
    return facts


def recall_requirements(family, contract):
    """Mirror the anchor-scan obligation composition for the same region."""
    from plan9_operators import RESULT_FAMILIES

    requirements = ["graph-observable-result"] if family in RESULT_FAMILIES else []
    requirements.extend("fact." + key for key in contract)
    requirements.append("host-binding-and-exits")
    return requirements


def _referenced(tree):
    names = set()

    def walk(node):
        if not isinstance(node, tuple):
            return
        head = node[0]
        if head == "var":
            names.add(node[1])
        elif head == "num":
            return
        elif head == "neg":
            walk(node[1])
        elif head in ("+", "-", "*", "/", "==", "!="):
            walk(node[1])
            walk(node[2])
        elif head == "distinct":
            names.update(node[1])
        elif head == "distinct_from":
            names.add(node[1])
            names.update(node[2])

    walk(tree)
    return names


class Engine:
    """Yield legacy-schema proposals for operator-library families."""

    def __init__(self, entries):
        self.operators = [CompiledOperator(entry) for entry in entries.values()]
        self.operators.sort(key=lambda op: op.family)

    def __call__(self, fn, reached, flow):
        if fn["goarch"] != "amd64":
            return
        regions = fn.get("regions", [])
        by_kind = {"function": [], "loop": [], "block": []}
        for region in regions:
            by_kind.setdefault(region["kind"], []).append(region)
        pointer_writes = {
            ins["id"]
            for block in reached
            for ins in block["instructions"]
            if ins.get("gc_pointer_writes")
        }
        code_by_region = {}
        all_instructions = [i for b in reached for i in b["instructions"]]
        for region in regions:
            ids = set(region["instructions"])
            code_by_region[id(region)] = [i for i in all_instructions if i["id"] in ids]
        yielded = set()
        scope_targets = {"function": "function", "loop": "loop", "chunk": "block"}
        for operator in self.operators:
            for pattern in operator.patterns:
                targets = by_kind.get(scope_targets[pattern.scope], [])
                for region in targets:
                    proposal = self._match_region(
                        fn, region, operator, pattern, flow, pointer_writes, code_by_region
                    )
                    if proposal is None:
                        continue
                    key = (operator.family, pattern.scope, tuple(region["blocks"]))
                    if key in yielded:
                        continue
                    yielded.add(key)
                    yield proposal

    def _match_region(self, fn, region, operator, pattern, flow, pointer_writes, code_by_region):
        code = code_by_region.get(id(region), [])
        if not code:
            return None
        initial = {
            name: spec["const"] for name, spec in pattern.variables.items() if "const" in spec
        }
        if pattern.shape.kind == "loop-tail":
            if region["kind"] != "loop" or len(region["blocks"]) != 1:
                return None
            matched = _match_loop_tail(pattern.shape, code, initial, flow)
        elif pattern.shape.kind == "chain":
            matched = _match_chain(pattern.shape, code, flow, initial)
        else:
            return None
        if matched is None:
            return None
        bound, by_node, by_address, repetitions = matched
        bound_ids = {ins["id"] for ins in by_node.values()}
        for _, rep_nodes in repetitions:
            bound_ids.update(ins["id"] for ins in rep_nodes.values())
        # Derives run before validation: a derives entry may bind a declared
        # variable (e.g. W from W_bits/8) that the shape cannot bind directly.
        derives = {}
        for key, tree in pattern.derives.items():
            try:
                bound[key] = evaluate(tree, bound)
            except ConstraintError:
                return None
            derives[key] = bound[key]
        if not self._check_variables(pattern, bound):
            return None
        if not self._check_constraints(pattern, bound, repetitions):
            return None
        ctx = {
            "fn": fn,
            "region": region,
            "code": code,
            "bound_ids": bound_ids,
            "bound": bound,
            "contract": operator.contract,
            "flow": flow,
            "pointer_writes": pointer_writes,
            "arch": fn["goarch"],
        }
        for name, args in pattern.predicates:
            handler = PREDICATES.get(name)
            if handler is None:
                return None
            if args:
                if not handler(ctx, args):
                    return None
            elif not handler(ctx):
                return None
        proposal = {
            "family": operator.family,
            "scope": pattern.scope,
            "blocks": list(region["blocks"]),
            "facts": _derive_facts(pattern.facts, bound, by_node, by_address),
        }
        if pattern.variables:
            proposal["bindings"] = {
                name: bound[name] for name in pattern.variables if name in bound
            }
        if pattern.derives:
            proposal["derives"] = derives
        if pattern.carried:
            proposal["carried"] = dict(pattern.carried)
        if pattern.kind == "proof":
            proposal["requirements"] = list(pattern.requirements or [])
        else:
            # Recall mirrors the anchor scan: no instruction narrowing, so the
            # match id and proposal fields stay identical for the same region.
            proposal["evidence"] = [ins["id"] for ins in by_node.values()]
            proposal["requirements"] = recall_requirements(operator.family, operator.contract)
        return proposal

    def _check_variables(self, pattern, bound):
        """Every declared variable must be bound and satisfy its domain."""
        for name, spec in pattern.variables.items():
            if "const" in spec:
                continue
            if name not in bound:
                return False
            value = bound[name]
            domain = spec.get("domain")
            if domain == "gpr64":
                if not (isinstance(value, str) and re.fullmatch(REG, value)):
                    return False
            else:
                if not isinstance(value, int):
                    return False
                if "range" in spec:
                    low, high = spec["range"]
                    if not low <= value <= high:
                        return False
        return True

    def _check_constraints(self, pattern, bound, repetitions):
        """Evaluate constraints on the final binding and on each repetition env.

        A constraint referencing repetition-only bindings (like a per-unit temp
        register) is additionally evaluated inside every repetition so that
        e.g. an alias between the temp and the accumulator fails in any unit.
        """
        for tree in pattern.constraints:
            try:
                if not evaluate_constraint(tree, bound):
                    return False
                names = _referenced(tree)
                for rep_env, _ in repetitions:
                    if names and names <= rep_env.keys() and not evaluate_constraint(tree, rep_env):
                        return False
            except ConstraintError:
                return False
        return True


def make_engine(entries=None):
    """Build an Engine from the operator library; None when nothing is migrated."""
    from plan9_library import load_operator_library

    entries = load_operator_library() if entries is None else entries
    if not entries:
        return None
    return Engine(entries)


def migrated_families(entries=None):
    from plan9_library import load_operator_library

    entries = load_operator_library() if entries is None else entries
    return frozenset(entries)


def main():
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--patterns", action="store_true", help="Print the loaded patterns and exit"
    )
    args = parser.parse_args()
    engine = make_engine()
    if engine is None:
        parser.exit(2, "operator library is empty\n")
    if args.patterns:
        for operator in engine.operators:
            for pattern in operator.patterns:
                print(
                    json.dumps(
                        {
                            "pattern": pattern.id,
                            "kind": pattern.kind,
                            "scope": pattern.scope,
                            "shape": pattern.shape.kind,
                            "predicates": [":".join(p) for p in pattern.predicates],
                        },
                        ensure_ascii=False,
                    )
                )


if __name__ == "__main__":
    main()
