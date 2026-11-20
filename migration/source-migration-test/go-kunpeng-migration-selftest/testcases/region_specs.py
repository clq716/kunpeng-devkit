"""Region functional-tier family specs (P1 framework, first batch).

Each spec synthesizes a CALLABLE wrapper around the region fragment using the
template's declared inputs/outputs (regions.json metadata), pairs it with an
independent pure-Go oracle, and asserts over deterministic cases. Execution
happens on arm64 (the same module discipline as kernel-build); on x86 hosts
the module is built/vetted and tests are skipped with a recorded reason.

Adding a family = append one SPEC entry; the driver needs no changes.
Families WITHOUT a spec are recorded as coverage gaps (record-only policy).
"""

ARG_REGS = ["R0", "R1", "R2", "R3", "R4", "R5"]


def _reg_bindings(spec_inputs, params, extra_scratch=("R19",)):
    """inputs -> consecutive arg regs; everything else gpr -> scratch pool."""
    binds = {}
    arg_i = 0
    for name in spec_inputs:
        binds[name] = ARG_REGS[arg_i]
        arg_i += 1
    scratch = iter(extra_scratch)
    for name, meta in params.items():
        # label-typed params are branch targets, not registers — the wrapper
        # binds them via branch_returns, never via the register pool.
        if name not in binds and name == name.lower() and (meta or {}).get("type") != "label":
            binds[name] = next(scratch, "R20")
    return binds


SPECS = [
    {
        "id": "u64-shift-left-zero",
        "go": "func region_u64_shift_left_zero(value, count uint64) uint64",
        "result_reg": "R0",
        "inputs": ["value", "count"],
        "oracle": """
func oracle_u64_shift_left_zero(value, count uint64) uint64 {
    if count >= 64 {
        return 0
    }
    return value << count
}
""",
        "cases": [
            (1, 0), (1, 1), (1, 4), (1, 63), (1, 64), (1, 65), (1, 100),
            (0xFFFFFFFFFFFFFFFF, 1), (0xFFFFFFFFFFFFFFFF, 63), (0xFFFFFFFFFFFFFFFF, 64),
            (0x8000000000000000, 1), (0, 10),
        ],
    },
    {
        "id": "u64-highest-set-index-scalar",
        "go": "func region_u64_highest_set_index(value uint64) uint64",
        "result_reg": "R0",
        "inputs": ["value"],
        "oracle": """
func oracle_u64_highest_set_index(value uint64) uint64 {
    if value == 0 {
        return 64
    }
    return uint64(63 - bits.LeadingZeros64(value))
}
""",
        "cases": [
            (1,), (2,), (3,), (1 << 63,), (0xDEADBEEFCAFEBABE,),
            (0xFFFFFFFFFFFFFFFF,), (0xFFFFFFFF0000,), (0,),
        ],
    },
    {
        "id": "u64-lowest-set-index-scalar",
        "go": "func region_u64_lowest_set_index(value uint64) uint64",
        "result_reg": "R0",
        "inputs": ["value"],
        "oracle": """
func oracle_u64_lowest_set_index(value uint64) uint64 {
    if value == 0 {
        return 64
    }
    return uint64(bits.TrailingZeros64(value))
}
""",
        "cases": [
            (1,), (2,), (3,), (1 << 63,), (0xDEADBEEFCAFEBABE,),
            (0xFFFFFFFFFFFFFFFF,), (0xFFFFFFFF0000,), (0,),
        ],
    },
    {
        "id": "u32-wrapped-range",
        "go": "func region_u32_wrapped_range(value, base, span uint64) uint64",
        "result_reg": "R0",
        "inputs": ["value", "base", "span"],
        # fragment: SUBW value-base -> scratch; CMPW span, scratch; BHS outside
        # 920B truth table (real ABI0 args): branch taken <=> (value-base) >=
        # span unsigned (incl. wrapped-below values) — the label IS the
        # out-of-range path; fall-through = in range, half-open [base, base+span).
        "branch_returns": {"outside": "0"},
        "fallthrough_return": "1",
        "oracle": """
func oracle_u32_wrapped_range(value, base, span uint64) uint64 {
    // 920B-verified asset predicate: in-range iff (value-base) < span
    // unsigned — half-open [base, base+span), wrap-aware.
    d := uint32(value - base)
    if d < uint32(span) {
        return 1
    }
    return 0
}
""",
        "cases": [
            (10, 0, 20), (10, 10, 20), (29, 10, 20), (30, 10, 20), (31, 10, 20),
            (0, 0, 1), (0, 0, 0), (0xFFFFFFFF, 0, 0),
            (5, 0xFFFFFFF0, 0x20),
        ],
    },
]
