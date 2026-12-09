# curve-add-complete: complete projective point addition (j-invariant 0)

## When to use

The source functions compute the projective sum c = a + b of two points on a
short Weierstrass curve with j-invariant 0 (curve coefficient a = 0), typically
named like curvePointAddComplete, curvePointAdd or pointAddComplete with a Go
shape `func xxxAddComplete(c, p1, p2 *point)` where a point is (x, y, z) stored
as three consecutive n-limb little-endian field elements. The complete formula
handles all input pairs uniformly, so callers never dispatch on special cases.
Point doubling as a distinct routine is a sibling operator and the route rules
are mutually exclusive; coordinate-wise field primitives (mod-add, mont
reduce, wide multiply) are separate operators.

## Semantics

Algorithm 7 of "Complete addition formulas for prime order elliptic curves"
(eprint 2015/1060) with the curve coefficient entering as b3 = 3*curve_b:

- t0 = X1X2, t1 = Y1Y2, t2 = Z1Z2
- t3 = (X1+Y1)(X2+Y2) - t0 - t1
- t4 = (Y1+Z1)(Y2+Z2) - t1 - t2
- x3 = (X1+Z1)(X2+Z2) - t0 - t2
- t0 = 3*t0, t2 = b3*t2
- z3 = t1 + t2, t1 = t1 - t2
- y3 = b3*x3, x3 = t4*y3, x3 = t3*t1 - x3
- y3 = t1*z3 + y3*t0, z3 = z3*t4 + t0*t3
- Output (x3, y3, z3); z3 == 0 marks the point at infinity (covers a == -b,
  operands at infinity, and both at infinity without branching).

Field contract: all coordinates and b3 share one Montgomery encoding
(value*R mod p, R = 2^(64*n)); every multiply is wide product + REDC + one
conditional subtract, and every add/sub re-canonicalizes, so all intermediates
satisfy 0 <= v < p with no top-limb slack (p < 2^(64*n) suffices). A sparse
b3 may be pre-folded by the caller; the kernel never assumes a particular
curve constant.

C entry (c2plan9 slice expansion):
`void CurvePointAddCompleteScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *b, int64_t blen, const uint64_t *b3, int64_t b3len, const uint64_t *p, int64_t plen, uint64_t p0inv)`
with n = min(clen/3, alen/3, blen/3, plen, b3len). c may exactly alias a or b
(all input reads precede the final stores); partial overlap is out of
contract; n above the temporary bound writes nothing.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`:

- `kp_fp_mul_wide_u64`, `kp_fp_mont_reduce_u64`, `kp_fp_reduce_chain_u64`:
  canonical Montgomery multiply.
- `kp_fp_add_chain_u64`, `kp_fp_sub_chain_u64`, `kp_fp_borrow_mask_u64`,
  `kp_fp_add_masked_chain_u64`: composed into a carry-aware canonical add
  (the self-add carry gates the conditional subtract, mirroring the doubling
  correction) and a masked add-back subtract.
- `kp_fp_moddouble_u64`, `kp_fp_copy_limb_u64`.

## Constant-time rules

- One uniform path: no branches on point equality, negation or infinity;
  corrections ride on borrow masks only.
- The triple must double into a separate temporary before adding: doubling
  in place and self-adding yields 4x, not 3x.
- Pass p, b3, p0inv as parameters; leaf routines never reference global
  curve-constant symbols.

## Known hazards from the upstream history

- Store-slot typos in interleaved complete-formula routines corrupt exactly
  one output coordinate, compile cleanly, and only fail on computed results;
  check every store slot against the coordinate contract.
- The final X3 subtracts one specific way: X3 = t3*t1 - t4*y3; swapping the
  operands silently negates the result.
- One canonical build tag gates the whole assembly file; do not add runtime
  feature dispatch inside these leaf routines.

## Verification

Differential oracle: implement Algorithm 7 over plain integers and
cross-check against independent affine addition (including doubling,
negation and infinity cases). Cover at minimum: a == b, a == -b, a or b at
infinity, both at infinity, c aliasing a and b, n in {0, 1, 2, 3, 4}, a small
prime zero-padded into a wider layout, n above the temporary bound writing
nothing, and p/b3 read-only checksums.
