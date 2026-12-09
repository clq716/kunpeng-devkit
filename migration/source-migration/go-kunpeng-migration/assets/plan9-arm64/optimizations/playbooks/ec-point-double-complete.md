# ec-point-double-complete: exception-free projective point doubling

## When to use

The source function computes c = 2*a for a projective short-Weierstrass point
a = (X:Y:Z) on a curve with j-invariant 0 (curve parameter a = 0), typically
named curvePointDoubleComplete, pointDoubleComplete or doublePointComplete
with a Go shape `func xxxDoubleComplete(c, a *point)` where a point holds
three consecutive n-limb little-endian coordinates. "Complete" means the
formula is exception-free: it is total, branch-free and needs no infinity or
corner-case special case, so it is safe for constant-time scalar multiplication
windows. This asset covers only the doubling step; point addition is a
separate operator and the two match_rules are mutually exclusive in both
directions. Field-level operations (moddouble, gfpDouble, fp2 arithmetic)
are excluded stems of this operator.

## Semantics

Parameterized complete doubling formula for prime order j-invariant 0 curves
(eprint 2015/1060, Algorithm 9), over canonical field values with t0 = Y^2:

- Z3 = 8*t0 (three successive carry-aware modular doublings)
- t1 = Y*Z, t2 = Z^2, t2 = 3b*Z^2 (the curve constant enters as 3b, a
  parameter in the same encoding as the coordinates; never hardcode b)
- X3 = t2*Z3, Y3 = t0 + t2, Z3 = t1*Z3
- t2 = 3*t2 (one double plus one canonical add), t0 = t0 - t2
- Y3 = t0*Y3 + X3
- t1 = X*Y, X3 = 2*t0*t1

Every intermediate is canonical (0 <= v < p). Each multiply is a wide
multiply plus parameterized Montgomery wide-reduce (semi-reduced < 2p) plus
one masked conditional subtract; adds, subs and doubles fold the carry or
borrow into the masked correction, so any odd modulus p < 2^(64n) works and
no top-limb slack is assumed. Inputs may be Montgomery-encoded; the kernel
is encoding-agnostic as long as coordinates, threeB and p share one encoding.

C entry point (c2plan9 slice expansion):
`void CurvePointDoubleCompleteScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *threeB, int64_t blen, const uint64_t *p, int64_t plen, uint64_t *scratch, int64_t slen, uint64_t p0inv)`
with n = min(clen/3, alen/3, blen, plen, slen/5). c must be disjoint from a;
scratch is caller-owned 5n limbs ([t0|t1|t2|wide 2n]).

## Primitives

From `atoms/primitives/crypto_storage_ops.h` (reused, nothing new):

- `kp_fp_mul_wide_u64`, `kp_fp_mont_reduce_u64`, `kp_fp_reduce_chain_u64`:
  the canonical field multiply (semi-reduced intermediate is mandatory to
  canonicalize; mont_reduce output alone stays < 2p).
- `kp_fp_moddouble_u64`: carry-aware doubling used for the 8*t0 chain and
  the final 2*X3.
- `kp_fp_add_chain_u64`, `kp_fp_sub_chain_u64`, `kp_fp_borrow_mask_u64`,
  `kp_fp_add_masked_chain_u64`: composed into the canonical add (carry
  suppresses the add-back) and canonical sub (single borrow, one masked
  add-back; x == y stays 0).

## Constant-time rules

- No data-dependent branches; corrections ride on carry/borrow masks or a
  flag select only.
- p and threeB enter as parameters; never reference global modulus symbols
  in leaf routines.
- No heap allocation in the hot path; the caller owns the scratch buffer.

## Known hazards from the upstream history

Four upstream bugfix commits hit exactly this file family (2023-07), all in
the arm64 port of the complete add/double formulas:

1. Missing store-back after an internal-call boundary: the difference
   computed by the subtract helper stayed in a register bank while the
   consumer re-loaded its operand from a stack slot, so the stale value was
   multiplied silently. Every helper result must be stored to its stack slot
   before the next helper call.
2. Store-slot typo: one token (y2in instead of y3t) sent a working value to
   the output slot. It compiles cleanly and only corrupts computed results.
3. Missing final output store: the early wrong store had already claimed the
   output slot, and the working bank was clobbered by the next coordinate,
   so the final store pass had to re-load and re-store Y3 at the end.
   Check every store slot against the coordinate contract line by line.
4. Formatting-only churn (tab/whitespace fixes) in the same file: do not let
   whitespace-only diffs distract from the store-sequence review.

One canonical build tag gates the whole assembly file; never dispatch on
runtime feature bits inside these leaf routines.

## Verification

Differential oracle: the generic reference is the formula above in plain
mod-p arithmetic. Cover at minimum: a = infinity (Z == 0), Y == 0, X == 0,
Z == 1, 3b == 0, a carry-producing double at the top limb, x == y subflows,
n in {1, 2, 3, 4}, scratch shorter than 5n (n must floor), p and threeB
read-only checksums, c-aliasing-a rejected as out of contract, and the point
staying on the curve for random inputs.
