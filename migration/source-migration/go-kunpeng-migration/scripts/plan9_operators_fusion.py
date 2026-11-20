"""Schedule two adjacent proved maps and emit one vector-length-agnostic loop."""

import itertools
import re

from plan9_operators_recognize import BELOW, EQUAL, STACK, argv

# Pointwise operations admitted by the lane emitter. Each fadd/fmul remains a
# separate instruction so two rounded operations cannot become an FMA.
POINTWISE = {
    "f64-add-constant": ("fadd", 8),
    "f64-multiply-constant": ("fmul", 8),
    "vector-add-f32": ("fadd", 4),
    "byte-xor": ("eor", 1),
    "bytes-and": ("and", 1),
    "bytes-or": ("orr", 1),
}
BRIDGE = {
    "MOVQ",
    "MOVL",
    "MOVSD",
    "MOVUPS",
    "MOVOU",
    "SHUFPD",
    "XORQ",
    "XORL",
    "CMPQ",
    "CMPL",
    "TESTQ",
    "TESTL",
    "JE",
    "JZ",
    "JEQ",
    "JMP",
}
LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
GPR = re.compile(r"R(?:[0-9]|1[0-7]|19|2[0-6])\Z")


def bridge(fn, a, b):
    """The first loop's only normal exit must lead to the second header.

    A second zero-count guard may bypass that loop when its count is zero.
    The skipped target must coincide with the second loop's sole exit.
    """
    blocks = {x["id"]: x for x in fn["blocks"]}
    edges = fn["edges"]

    def outgoing(ids):
        return [e for e in edges if e["from"] in ids and e.get("to") not in ids]

    last = outgoing(set(a["blocks"]))
    after = outgoing(set(b["blocks"]))
    if len(last) != 1 or len(after) != 1 or not after[0].get("to"):
        return
    target = last[0].get("to")
    end = after[0]["to"]
    visited = []
    while target not in b["blocks"]:
        if target not in blocks or target in visited:
            return
        node = blocks[target]
        for i in node["instructions"]:
            args = i["args"]
            if i["op"] not in BRIDGE or (len(args) > 1 and "(" in args[-1]):
                return
            if any("(" in raw and not STACK.fullmatch(raw.replace(" ", "")) for raw in args):
                return
        visited.append(target)
        successors = outgoing({target})
        if len(successors) == 2 and any(e.get("to") == end for e in successors):
            code = node["instructions"]
            if (
                len(code) < 2
                or code[-1]["op"] not in EQUAL
                or not any(e["kind"] == "taken" and e["to"] == end for e in successors)
            ):
                return
            count = b["map"]["counter"]
            if (code[-2]["op"], argv(code[-2])) not in {("TESTQ", (count, count)), ("CMPQ", (count, "$0"))}:
                return
            successors = [e for e in successors if e.get("to") != end]
        if len(successors) != 1:
            return
        target = successors[0].get("to")
    allowed = set(a["blocks"]) | set(visited) | set(b["blocks"])
    if any(e["from"] not in allowed and e.get("to") in set(visited) | set(b["blocks"]) for e in edges):
        return
    return visited


def common_slice_pair(fn, first, second, between, declarations):
    """Prove the common single-slice, two-pass map without hand-entered facts."""
    left, right = first["map"], second["map"]
    for part in (left, right):
        if (
            part["family"] not in {"f64-add-constant", "f64-multiply-constant"}
            or part["step"] != 1
            or part["latch"] not in BELOW
            or part["src"] != [part["dst"]]
            or len(part["constant_regs"]) != 1
        ):
            return False
    if any(left[key] != right[key] for key in ("index", "counter", "dst")):
        return False
    it, n, data = left["index"], left["counter"], left["dst"]
    if len({it, n, data}) != 3:
        return False
    blocks = {b["id"]: b for b in fn["blocks"] if b.get("reachable")}
    entry = blocks[fn["entry"]]
    before = [e for e in fn["edges"] if e["from"] == entry["id"]]
    targets = {e["kind"]: e.get("to") for e in before}
    if set(targets) != {"taken", "fallthrough"}:
        return False
    ret = blocks[targets["taken"]]
    if [i["op"] for i in ret["instructions"]] != ["RET"]:
        return False
    pre = entry["instructions"]
    if len(pre) < 4 or pre[-1]["op"] not in EQUAL or pre[-2]["op"] != "TESTQ" or argv(pre[-2]) != (n, n):
        return False
    init = blocks[targets["fallthrough"]]

    def clears(b):
        code = b["instructions"]
        return len(code) == 1 and code[0]["op"] == "XORQ" and argv(code[0]) == (it, it)

    if not clears(init) or len(between) != 1 or not clears(blocks[between[0]]):
        return False
    fg, sg = first["blocks"][0], second["blocks"][0]

    def goes(b, kind, dest):
        return [e.get("to") for e in fn["edges"] if e["from"] == b and e["kind"] == kind] == [dest]

    if not (
        goes(init["id"], "next", fg)
        and goes(fg, "fallthrough", between[0])
        and goes(sg, "fallthrough", ret["id"])
        and goes(between[0], "next", sg)
        and goes(fg, "taken", fg)
        and goes(sg, "taken", sg)
    ):
        return False
    if len(blocks) != 6:
        return False
    params = {}
    for i in pre[:-2]:
        a = argv(i)
        if i["op"] not in {"MOVQ", "MOVSD"} or len(a) != 2 or not STACK.fullmatch(a[0]) or a[1] in params:
            return False
        params[a[1]] = a[0].split("+")[0]
    value = params.get(data, "")
    slice_name = value[:-5]
    if not value.endswith("_base") or params.get(n) != slice_name + "_len":
        return False
    constants = {p["constant_regs"][0] for p in (left, right)}
    if any(argv(i)[-1] in constants for bid in (fg, sg) for i in blocks[bid]["instructions"][:-3]):
        return False
    if not all(c in params for c in constants):
        return False
    # The host ABI and slice element type are part of the proof. Both passes
    # reach their RET with no intervening observer of intermediate writes.
    return any(
        re.search(r"\b" + re.escape(slice_name) + r"\s+\[\]float64\b", h["signature"]) for h in declarations
    )


def proposals(fn, matches, declarations=()):
    loops = [m for m in matches if m.get("map") and m["scope"] == "loop"]
    blocks = {b["id"]: b for b in fn["blocks"]}
    for first, second in itertools.permutations(loops, 2):
        if first["family"] not in POINTWISE or second["family"] not in POINTWISE:
            continue
        if first["map"]["size"] != second["map"]["size"] or set(first["blocks"]) & set(second["blocks"]):
            continue
        between = bridge(fn, first, second)
        if between is None:
            continue
        parts = [dict(m["map"], family=m["family"]) for m in (first, second)]
        # Bind physical streams independently even when source instructions reuse
        # the same x86 register: register allocation can change across loops.
        for num, p in enumerate(parts):
            p["dst"] = f"{num}:{p['dst']}"
            p["src"] = [f"{num}:{s}" for s in p["src"]]
            if p["constant_regs"]:
                p["constant"] = f"{num}:{p['constant_regs'][0]}"
        needed = list(
            dict.fromkeys(
                first["requirements"]
                + second["requirements"]
                + [
                    "same-execution-domain",
                    "bridge-state-restored",
                    "ordinary-memory-no-observers",
                    "preserve-exceptions-and-rounding",
                    "resumable-early-exits-absent",
                ]
            )
        )
        needed = [r for r in needed if r != "no-region-implementation"]
        if common_slice_pair(fn, first, second, between, declarations):
            needed = []
        covered = first["blocks"] + between + second["blocks"]
        yield {
            "kind": "fusion",
            "family": "fusion",
            "scope": "loop",
            "blocks": covered,
            "instructions": [i["id"] for bid in covered for i in blocks[bid]["instructions"]],
            "requirements": needed,
            "status": "pending",
            "evidence": first["evidence"] + second["evidence"],
            "templates": [
                {"id": "fused-sve", "isa": "sve", "scope": "region", "conditions": {"dispatch": "SVE"}}
            ],
            "fusion": {
                "parts": parts,
                "members": [first["id"], second["id"]],
                "runtime_guards": ["equal-counts", "exact-or-disjoint-spans"],
                "clobbers": ["P0", "Z0", "Z1", "Z2", "Z3", "Z4", "Z5", "NZCV", "scratch[0]", "scratch[1]"],
                "continuations": {
                    "fallback": "original two-pass path, input bindings intact",
                    "done": "resume after both loops with required live-outs reconstructed by host",
                },
            },
        }


def render_fusion(candidate, bindings):
    """Use register bindings supplied by the arm64 host and branch back on failed guards.

    bindings: {label,fallback,done,spans:{stream:Rn},constants:{key:Rn},
               counts:[Rn,Rm],scratch:[Ri,Rj]}.
    Float constants are their IEEE bits in GPRs. Clobbers P0, Z0-Z5, NZCV and scratch.
    """
    if candidate.get("kind") != "fusion" or candidate["status"] != "matched" or candidate["requirements"]:
        raise ValueError("fusion requires a proved adjacent pair and closed host obligations")
    head, fallback, done = [bindings[k] for k in ("label", "fallback", "done")]
    if not all(isinstance(x, str) and LABEL.fullmatch(x) for x in (head, fallback, done)):
        raise ValueError("invalid fusion label binding")
    if len({f"{head}_loop", done, fallback}) != 3:
        raise ValueError("fusion labels collide")
    spans = bindings["spans"]
    constants = bindings.get("constants", {})
    counts = bindings["counts"]
    parts = candidate["fusion"]["parts"]
    if len(parts) != 2 or any(p["family"] not in POINTWISE for p in parts):
        raise ValueError("unsupported fused operation")
    size = POINTWISE[parts[0]["family"]][1]
    if any(p["size"] != size or POINTWISE[p["family"]][1] != size for p in parts):
        raise ValueError("incompatible element widths")
    streams = {s for p in parts for s in [p["dst"], *p["src"]]}
    inputs = {p["constant"] for p in parts if "constant" in p}
    if set(spans) != streams or set(constants) != inputs or len(counts) != 2 or len(bindings["scratch"]) != 2:
        raise ValueError("fusion requires exact stream, constant, count, and scratch bindings")
    if set(spans.values()) & (set(constants.values()) | set(counts)) or set(constants.values()) & set(counts):
        raise ValueError("A pointer, floating constant and element count require distinct input registers")
    regs = list(spans.values()) + list(constants.values()) + counts
    it, tmp = bindings["scratch"]
    if any(not isinstance(r, str) or not GPR.fullmatch(r) for r in regs + [it, tmp]):
        raise ValueError("invalid target GPR binding")
    if it == tmp or it in regs or tmp in regs:
        raise ValueError("scratch aliases a live input")

    def register_unit(name):
        # Go's Fn/Vn and the low pieces of Zn share the physical vector register.
        match = re.fullmatch(r"[FVZ](\d+)(?:\..*)?", name.upper())
        return "Z" + match[1] if match else name.upper()

    live = bindings.get("live_registers", [])
    if not isinstance(live, list) or not all(isinstance(r, str) for r in live):
        raise TypeError("live_registers must list target register names")
    clobber = {"P0", "NZCV", it, tmp, *(f"Z{i}" for i in range(6))}
    if bindings.get("live_flags") or any(register_unit(r) in clobber for r in live):
        raise ValueError("Fusion clobbers live host state; preserve it at both continuations")
    x = lambda r: "x" + r[1:]
    suffix, memop, inc = {8: ("d", "d", "incd"), 4: ("s", "w", "incw"), 1: ("b", "b", "incb")}[size]
    shift = size.bit_length() - 1
    lines = [f"CMP {counts[0]}, {counts[1]}", f"BNE {fallback}", f"CBZ {counts[0]}, {done}"]
    writes = {spans[p["dst"]] for p in parts}
    may_overlap = [
        pair for pair in itertools.combinations(sorted(set(spans.values())), 2) if writes.intersection(pair)
    ]
    reserved = {f"{head}_loop", done, fallback}
    for j, (a, b) in enumerate(may_overlap):
        lower = f"{head}_lower{j}"
        compare = f"{head}_check{j}"
        same = f"{head}_safe{j}"
        if reserved.intersection([lower, compare, same]):
            raise ValueError("overlapping fusion labels")
        # Ordered unsigned pointer difference divided by stride avoids an overflowing n*stride.
        lines.extend(
            [
                f"CMP {b}, {a}",
                f"BEQ {same}",
                f"BLO {lower}",
                f"SUB {b}, {a}, {tmp}",
                f"B {compare}",
                f"{lower}:",
                f"SUB {a}, {b}, {tmp}",
                f"{compare}:",
            ]
        )
        if shift:
            lines.append(f"LSR ${shift}, {tmp}, {tmp}")
        lines.extend([f"CMP {counts[0]}, {tmp}", f"BLO {fallback}", f"{same}:"])
    const_vectors = {k: f"z{i + 4}" for i, k in enumerate(sorted(constants))}
    for k, z in const_vectors.items():
        lines.append(f"// SVE: dup {z}.{suffix}, {x(constants[k])}")
    lines.extend([f"MOVD ZR, {it}", f"{head}_loop:", f"// SVE: whilelo p0.{suffix}, {x(it)}, {x(counts[0])}"])

    def address(r):
        return f"[{x(r)}, {x(it)}" + (f", lsl #{shift}" if shift else "") + "]"

    # Forward a value when its source and preceding destination share an actual
    # bound pointer register. Distinct registers that happen to hold equal
    # addresses are also correct: loads see the preceding predicated store.
    previous = None
    for index, part in enumerate(parts):
        opcode = POINTWISE[part["family"]][0]
        dst = spans[part["dst"]]
        values = []
        for j, source in enumerate(part["src"]):
            reg = spans[source]
            if previous and reg == previous[0]:
                values.append(previous[1])
            else:
                z = f"z{index * 2 + j}"
                values.append(z)
                lines.append(f"// SVE: ld1{memop} {{{z}.{suffix}}}, p0/z, {address(reg)}")
        if "constant" in part:
            values.append(const_vectors[part["constant"]])
        if len(values) != 2:
            raise ValueError("unsupported fused operator arity")
        lhs, rhs = values
        if opcode in {"and", "orr", "eor"}:
            lines.append(f"// SVE: {opcode} {lhs}.d, {lhs}.d, {rhs}.d")
        else:
            lines.append(f"// SVE: {opcode} {lhs}.{suffix}, p0/m, {lhs}.{suffix}, {rhs}.{suffix}")
        lines.append(f"// SVE: st1{memop} {{{lhs}.{suffix}}}, p0, {address(dst)}")
        previous = (dst, lhs)
    lines.extend([f"// SVE: {inc} {x(it)}", f"CMP {counts[0]}, {it}", f"BLO {head}_loop", f"B {done}"])
    return "\n".join(lines) + "\n"
