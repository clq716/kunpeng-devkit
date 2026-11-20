"""Compound source roles, required value edges and their target expansions."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Sequence:
    id: str
    corpus: str
    steps: tuple
    target: tuple
    conditions: str
    implementation: str = ""
    links: tuple = ()  # (defining role, consuming role, bound value or architectural flag)
    control_links: tuple = ()  # (branch role, role on its fallthrough arm)


SEQUENCES = []


def define(id, corpus, steps, target, conditions, implementation="", *, links=(), control_links=()):
    SEQUENCES.append(
        Sequence(
            id,
            corpus,
            tuple(steps),
            tuple(target.split("; ")),
            conditions,
            implementation,
            tuple(links),
            tuple(control_links),
        )
    )


define(
    "S34.signed-greater.branch",
    "S34 C16",
    [("CMPQ", "lhs:g rhs:g"), ("JGT|JG|JNLE", "exit:label")],
    "CMP {rhs}, {lhs}; BGT {exit}",
    "signed_relation flags_consumers local_target",
    "branch-signed-greater",
    links=((0, 1, "branch-flags"),),
)
define(
    "S161.end-around-carry",
    "S161",
    [("ADDQ", "src:g dst:g"), ("ADCQ", "0 dst:g")],
    "ADDS {src}, {dst}, {dst}; ADC ZR, {dst}, {dst}",
    "flags_dead_or_rebuilt",
    links=((0, 1, "dst"), (0, 1, "CF")),
)
for src, target, ident in (
    ("BSFQ", "RBIT {src}, {tmp}; CLZ {tmp}, {dst}", "S155"),
    ("BSRQ", "CLZ {src}, {tmp}; CMP $64, {tmp}; EOR $63, {tmp}, {dst}; CSEL EQ, {tmp}, {dst}, {dst}", "S156"),
):
    define(
        ident + ".zero-sentinel",
        ident,
        [(src, "src:g dst:g"), ("JNE|JNZ", "join:label"), ("MOVQ", "64 dst:g")],
        target,
        "join_is_next_instruction flags_dead_or_rebuilt",
        links=((0, 1, "ZF"),),
        control_links=((1, 2),),
    )
for branch, instr in (("JCS|JC|JLO|JB|JNAE", "BLO"), ("JLS|JBE|JNA", "BLS")):
    define(
        "C91." + instr.lower(),
        "C91",
        [("CMPQ", "value:g errno"), (branch, "exit:label")],
        "MOVD $-4095, {tmp}; CMP {tmp}, {value}; " + instr + " {exit}",
        "local_target comparison_flags_contract",
        links=((0, 1, "branch-flags"),),
    )
define(
    "S160.first-different-byte",
    "S160",
    [
        ("MOVQ", "left:mem value:g"),
        ("XORQ", "right:mem value:g"),
        ("JEQ|JZ", "next:label"),
        ("BSFQ|TZCNTQ", "value:g pos:g"),
        ("SHRQ|SHRL", "3 pos:g"),
    ],
    "MOVD {left}, {value}; MOVD {right}, {tmp2}; EOR {tmp2}, {value}, {value}; CBZ {value}, {next}; RBIT {value}, {pos}; CLZ {pos}, {pos}; LSR $3, {pos}, {pos}",
    "ordinary_memory little_endian first_difference_contract flags_dead_or_rebuilt local_target",
    links=((0, 1, "value"), (1, 2, "ZF"), (1, 3, "value"), (3, 4, "pos")),
    control_links=((2, 3),),
)
for scan, last in (("BSFL", False), ("BSRL", True)):
    define(
        "V145." + scan.lower(),
        "V145",
        [
            ("PCMPEQB", "subject:x r1:x"),
            ("PCMPEQB", "subject:x r2:x"),
            ("POR", "r1:x r2:x"),
            ("PMOVMSKB", "r2:x mask:g"),
            (scan, "mask:g pos:g"),
        ],
        "VCMEQ {subject}.B16, {r1}.B16, {vec}.B16; VCMEQ {subject}.B16, {r2}.B16, {vec2}.B16; VORR {vec}.B16, {vec2}.B16, {vec}.B16; "
        + (
            "VMOV {vec}.D[1], {tmp}; CBNZ {tmp}, {label}_high; VMOV {vec}.D[0], {tmp}; MOVD ZR, {tmp2}; B {label}_scan; {label}_high:; MOVD $8, {tmp2}; {label}_scan:; CLZ {tmp}, {tmp}; EOR $63, {tmp}, {tmp}"
            if last
            else "VMOV {vec}.D[0], {tmp}; CBNZ {tmp}, {label}_low; VMOV {vec}.D[1], {tmp}; MOVD $8, {tmp2}; B {label}_scan; {label}_low:; MOVD ZR, {tmp2}; {label}_scan:; RBIT {tmp}, {tmp}; CLZ {tmp}, {tmp}"
        )
        + "; ADD {tmp}>>3, {tmp2}, {pos}",
        "asimd_available upper_state_contract input_masks_distinct nonzero_match mask_and_intermediate_vectors_dead flags_dead_or_rebuilt",
        links=((0, 2, "r1"), (1, 2, "r2"), (2, 3, "r2"), (3, 4, "mask")),
    )
define(
    "V146.ascii-lower-4",
    "V146",
    [
        ("PSUBB", "offset:x value:x"),
        ("PCMPGTB", "limit:x value:x"),
        ("PANDN", "increment:x value:x"),
        ("PADDB", "value:x output:x"),
    ],
    "VSUB {offset}.B16, {value}.B16, {value}.B16; VCMGT {limit}.B16, {value}.B16, {value}.B16; VBIC {value}.B16, {increment}.B16, {value}.B16; VADD {value}.B16, {output}.B16, {output}.B16",
    "asimd_available upper_state_contract ascii_lower_constants unsigned_byte_contract",
    links=((0, 1, "value"), (1, 2, "value"), (2, 3, "value")),
)
