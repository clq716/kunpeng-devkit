"""Graph queries for operation families that can have several source instruction forms.

An anchor supplies evidence and candidates. The remaining semantic conditions
are tested independently. Reaching-def edges must connect anchors that consume
one another; co-occurring opcodes in unrelated computations cannot satisfy a chain.
"""

import re
from functools import cache, lru_cache

from plan9_operators_recognize import REG

ADDRESS_REGISTER = {"amd64": re.compile(REG), "arm64": re.compile(r"R(?:[0-9]|[12][0-9]|30)")}

# Each row describes alternative value-flow chains. Terms are regexes over normalized opcodes.
PATTERNS = {
    "packed-fields-extract": [("SHRL|VPSRLD",), ("ANDL|VPANDD",)],
    "bounded-code-concat": [("SHLL|VPSLLVD", "ORL|VPORD")],
    "bitstream-append-lsb": [("SHLQ", "ORQ", "@store")],
    "bounded-first-difference": [
        ("@sequence:S160",),
        ("V?PCMPEQB", "V?PMOVMSKB", "BSF[QL]|TZCNT[QL]"),
        ("XORQ", "BSFQ|TZCNTQ", "SHR[QL]"),
    ],
    "byte-xor": [("XOR[BQL]|V?PXOR[DQ]?|EOR", "@store")],
    "bytes-and": [("AND[BQL]|V?PAND[DQ]?", "@store")],
    "bytes-or": [("OR[BQL]|V?POR[DQ]?", "@store")],
    "byte-count-equal": [("V?PCMPEQB", "V?PMOVMSKB", "POPCNT[QL]"), ("CMPB", "SET(EQ|Z)", "ADD[QL]")],
    "hash-index-update": [("CRC32[QL]", "AND[QL]"), ("IMUL[QL]", "SHR[QL]", "AND[QL]")],
    "bytes-equal": [("V?PCMPEQB", "V?PMOVMSKB", "CMP[QL]|XOR[QL]"), ("CMP[BWLQ]", "J(NE|NZ)")],
    "bytes-compare": [("CMPB", "J(A|B|HI|LO)"), ("V?PCMPEQB", "V?PMOVMSKB", "BSF[QL]|TZCNT[QL]")],
    "bytes-index-byte": [("V?PCMPEQB", "V?PMOVMSKB", "BSF[QL]|TZCNT[QL]"), ("CMPB", "J(E|EQ|Z)")],
    "byte-find-any2": [("V?PCMPEQB", "V?POR", "V?PMOVMSKB", "BSF[QL]|TZCNT[QL]")],
    "byte-last-any2": [("V?PCMPEQB", "V?POR", "V?PMOVMSKB", "BSR[QL]|LZCNT[QL]")],
    "ascii-valid": [("V?PMOVMSKB", "(CMP|TEST)[QL]"), ("TESTB", "J(NE|NZ|S|MI)")],
    "ascii-printable": [("V?PCMPGTB", "V?PANDN", "V?PMOVMSKB"), ("SUB[BQL]", "CMP[BQL]", "J(A|HI|B|LO)")],
    "bytes-ascii-lower": [("ADD[BQL]|V?PADD[BQL]|OR[BQL]|V?POR", "@store")],
    "u64-sum": [("ADDQ|V?PADDQ", "ADDQ|V?PADDQ")],
    "i32-max": [("CMPL", "CMOVL(GT|GE|LT|LE)"), ("V?PMAXSD",)],
    "u32-max": [("CMPL", "CMOVL(HI|HS|CS|CC|LS)"), ("V?PMAXUD",)],
    "f64-add-constant": [("@atom:V105:V?ADD(SD|PD)", "@store"), ("ADD(SD|PD)|VADD(SD|PD)", "@store")],
    "f64-multiply-constant": [("@atom:V105:V?MUL(SD|PD)", "@store"), ("MUL(SD|PD)|VMUL(SD|PD)", "@store")],
    "vector-add-f32": [("ADD(SS|PS)|VADD(SS|PS)", "@store")],
    "vector-dot-f32": [("V?MUL(SS|PS)", "V?ADD(SS|PS)")],
    "vector-dot-f64": [("V?MUL(SD|PD)", "V?ADD(SD|PD)")],
    "vector-distance-squared-f64": [("V?SUB(SD|PD)", "V?MUL(SD|PD)", "V?ADD(SD|PD)")],
    "vector-dot-u8": [("IMUL[QL]|V?PMULL[DW]|V?PMULUDQ", "ADD[QL]|V?PADD[QL]")],
    "words-reverse32": [("BSWAPL|V?PSHUFB|MOVBEL", "@store")],
    "words-reverse64": [("BSWAPQ|V?PSHUFB|MOVBEQ", "@store")],
    "bytes-popcount": [("POPCNT[QL]|VPOPCNT[BWDQ]", "ADD[QL]|V?PADD[BWDQ]")],
    "bytes-hamming": [("XOR[BQL]|V?PXOR[DQ]?", "POPCNT[QL]|VPOPCNT[BWDQ]")],
    "bytes-internet-sum": [("ADD[WQL]", "ADC[WQL]"), ("SHR[QL]", "ADD[WQL]")],
    "u64-highest-set-index": [("BSRQ|LZCNTQ",)],
    "u64-lowest-set-index": [("BSFQ|TZCNTQ",)],
    "u32-wrapped-range": [("SUBL|LEAL", "CMPL", "J(B|CS|LO|AE|CC|HS)")],
    "u64-shift-left-zero": [("SHLQ|SHLXQ",)],
    "u32-indexed-lookup": [("@index4", "@store")],
    "u8-indexed-u32-lookup": [("@index1", "@index4", "@store")],
    "packed-bit-buffer-commit": [("SHR[QL]|SHRX[QL]", "@store"), ("@store", "@store")],
    "packed-bit-buffer-commit-exact": [("SHR[QL]|SHRX[QL]", "@store")],
    # Mixed encoders require a proved graph for both the producer and the ordered writer.
    "table-code-encode": [],
    "packed-token-encode": [],
    "lz77-input-position": [("SUBQ|LEAQ", "LEAQ|ADDQ")],
    "token-cursors": [("SHLQ|LEAQ", "ADDQ|LEAQ")],
    "literal-token": [("ORL|ADDL|LEAL", "@store")],
}


@lru_cache(maxsize=128)
def expression(raw):
    return re.compile(raw)


def memory_accesses(ins):
    """Resolve a memory effect to its ordered AST operand, including older ordinal-only records."""
    operands = ins.get("operands", [])
    for effect in ins.get("memory", []):
        address = effect.get("address")
        ordinal = effect.get("operand")
        if address is None and type(ordinal) is int and 0 <= ordinal < len(operands):
            address = operands[ordinal]
        if not isinstance(address, dict) or address.get("kind") != "memory":
            address = {}
        yield effect, address


def address_space(address, arch):
    regs = ADDRESS_REGISTER.get(arch)
    symbol = address.get("symbol", {})
    if regs is None or not isinstance(symbol, dict):
        return None
    pseudo = symbol.get("pseudo")
    base, index = address.get("base"), address.get("index")
    if pseudo and base and pseudo != base:
        return None
    if "FP" in (pseudo, base):
        # An indexed frame reference can extend beyond an individual ABI slot.
        return "stack" if index else "abi-slot"
    if pseudo == "SP" or base in ("SP", "RSP"):
        return "stack"
    if index and (not isinstance(index, str) or not regs.fullmatch(index)):
        return None
    if index and arch == "amd64" and address.get("scale") not in (1, 2, 4, 8):
        return None
    if not index and address.get("scale"):
        return None
    if pseudo == "SB" and symbol.get("name") and base in (None, "", "SB"):
        return "data"
    if (
        not pseudo
        and not symbol
        and (base or index)
        and (not base or isinstance(base, str) and regs.fullmatch(base))
    ):
        return "data"
    return None


def anchors(code, flow, rules, arch="amd64"):
    by_id = {i["id"]: i for i in code}

    @cache
    def data_accesses(node):
        return [(m, a) for m, a in memory_accesses(by_id[node]) if address_space(a, arch) == "data"]

    @cache
    def nodes(term):
        if term.startswith("@sequence:"):
            corpus = term.split(":", 1)[1] + "."
            return {
                key
                for key, ins in by_id.items()
                if any(
                    rule.startswith(corpus) and any(set(path) <= by_id.keys() for path in paths)
                    for rule, paths in ins.get("atomic_sequence_footprints", {}).items()
                )
            }
        if term.startswith("@atom:"):
            _, corpus, operation = term.split(":", 2)
            return {
                key
                for key, ins in by_id.items()
                if any(
                    corpus in f["corpus_ids"] and expression(operation).fullmatch(f["op"])
                    for f in ins.get("atomic_forms", [])
                )
            }
        if term == "@store":
            return {
                k
                for k in by_id
                if any(m.get("access") in ("write", "read-write") for m, _ in data_accesses(k))
            }
        if term in {"@index1", "@index4"}:
            scale = int(term[-1])
            return {
                k
                for k in by_id
                if any(
                    m.get("access") == "read"
                    and m.get("width_bits") == 8 * scale
                    and a.get("scale") == scale
                    and a.get("index")
                    and not a.get("shift")
                    for m, a in data_accesses(k)
                )
            }
        r = expression(term)
        return {
            k
            for k, i in by_id.items()
            if any(r.fullmatch(f["op"]) for f in i.get("atomic_forms", []))
            or (not i.get("atomic_forms", []) and r.fullmatch(i["op"]))
        }

    @cache
    def inputs(node):
        return {producer for value in by_id[node]["reads"] for producer in flow.defs(node, value)}

    def links(term, later):
        direct = inputs(later)
        pool = set(direct)
        # Reaching values may be copied or zero/sign-extended before use. Avoid
        # unbounded transitive traversal through unrelated arithmetic or loops.
        for parent in direct:
            if parent in by_id and re.fullmatch(r"V?MOV[A-Z0-9]+", by_id[parent]["op"]):
                pool.update(inputs(parent))
        return sorted(nodes(term) & pool)

    def follow(terms, trail):
        if not terms:
            return trail
        for node in links(terms[-1], trail[0]):
            # A recurrence is a real def reaching itself over a back edge.
            found = follow(terms[:-1], [node, *trail])
            if found:
                return found

    for family in rules:
        for seq in PATTERNS.get(family, []):
            trail = next((t for end in sorted(nodes(seq[-1])) if (t := follow(seq[:-1], [end]))), None)
            if trail:
                yield family, list(dict.fromkeys(trail))
                break
