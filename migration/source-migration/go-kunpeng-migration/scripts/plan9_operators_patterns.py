"""Graph queries for operation families that can have several source instruction forms.

An anchor supplies evidence and candidates. The remaining semantic conditions
are tested independently. Reaching-def edges must connect anchors that consume
one another; co-occurring opcodes in unrelated computations cannot satisfy a chain.
"""

import re
from collections import defaultdict
from functools import cache, lru_cache

# Each row describes alternative value-flow chains. Terms are regexes over normalized opcodes.
PATTERNS = {
    "bounded-first-difference": [
        ("@sequence:S160",),
        ("V?PCMPEQB", "V?PMOVMSKB", "BSF[QL]|TZCNT[QL]"),
        ("XORQ", "BSFQ|TZCNTQ", "SHR[QL]"),
    ],
    "byte-xor": [("XOR[BQL]|V?PXOR[DQ]?|EOR", "@store")],
    "bytes-and": [("AND[BQL]|V?PAND[DQ]?", "@store")],
    "bytes-or": [("OR[BQL]|V?POR[DQ]?", "@store")],
    "byte-count-equal": [("V?PCMPEQB", "V?PMOVMSKB", "POPCNT[QL]"), ("CMPB", "SET(EQ|Z)", "ADD[QL]")],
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
    "lz77-input-position": [("SUBQ|LEAQ", "LEAQ|ADDQ")],
    "token-cursors": [("SHLQ|LEAQ", "ADDQ|LEAQ")],
    "literal-token": [("ORL|ADDL|LEAL", "@store")],
}


def query_graph(cpg):
    values = defaultdict(set)
    for e in cpg["edges"]:
        if e["kind"] == "reaching_def":
            values[e["to"]].add(e["from"])
    return values


@lru_cache(maxsize=128)
def expression(raw):
    return re.compile(raw)


def anchors(code, deps, rules):
    by_id = {i["id"]: i for i in code}
    ordinary = lambda i: [m for m in i.get("memory", []) if "(FP)" not in i["args"][m["operand"]]]

    @cache
    def nodes(term):
        if term.startswith("@sequence:"):
            corpus = term.split(":", 1)[1] + "."
            return {
                key
                for key, ins in by_id.items()
                if any(rule.startswith(corpus) for rule in ins.get("atomic_sequences", []))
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
            return {k for k, i in by_id.items() if any("write" in m["access"] for m in ordinary(i))}
        if term in {"@index1", "@index4"}:
            scale = int(term[-1])
            return {
                k
                for k, i in by_id.items()
                if any(
                    "read" in m["access"] and f"*{scale})" in i["args"][m["operand"]].replace(" ", "")
                    for m in ordinary(i)
                )
            }
        r = expression(term)
        return {
            k
            for k, i in by_id.items()
            if any(r.fullmatch(f["op"]) for f in i.get("atomic_forms", []))
            or (not i.get("atomic_forms", []) and r.fullmatch(i["op"]))
        }

    def links(term, later):
        direct = deps.get(later, ())
        pool = set(direct)
        # Reaching values may be copied or zero/sign-extended before use. Avoid
        # unbounded transitive traversal through unrelated arithmetic or loops.
        for parent in direct:
            if parent in by_id and re.fullmatch(r"V?MOV[A-Z0-9]+", by_id[parent]["op"]):
                pool.update(deps.get(parent, ()))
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
