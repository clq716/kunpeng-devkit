# fp2-mulab-u: full GF(p^2) product scaled by the extension generator u

## When to use

The source functions compute the complete two-operand quadratic-extension
product multiplied once more by the twist generator u, typically named
`gfp2MulU`, `fp2MulU` or `mulABU` with a Go shape `func xxxMulU(c, a, b *elem)`
over GF(p)[u]/(u^2 + 2) where an element is xu + y stored as two consecutive
n-limb little-endian coordinates. This asset covers only the binary
a * b * u form. The unary multiply-by-u step (a * u, one input, coordinate
pass-through) is the separate fp2-mul-u operator; a plain a * b product
without the u scaling is a different operator. The match_rules exclude the
unary mulu1/mulbyu/twistmulu stems and the copy stems in both directions.

## Semantics

For a = (ax, ay), b = (bx, by) with u^2 = -2:

- cx = ay*by - 2*ax*bx (mod p)
- cy = -2*(ax*by + ay*bx) (mod p)

Three base-field products in Karatsuba shape, each fused with a Montgomery
wide reduction (REDC), so the operation stays in the caller's Montgomery
domain: aR, bR in gives (a*b*u)*R out. Pipeline:

1. p2 = 2*p as a literal integer via a plain add chain (top-limb slack
   4*p <= 2^(64n) keeps the carry-out at zero). Never derive p2 with a
   modular self-double: that reduces 2*p back to p and corrupts every
   semi-reduced correction downstream.
2. ta = ax + ay, tb = bx + by semi-reduced (< 2p) via modadd with 2p
   correction; ta*tb < 4p^2 <= p*R stays inside the REDC contract x < p*R.
3. r0 = REDC(ay*by), r1 = REDC(ax*bx), r2 = REDC(ta*tb), each canonicalized
   with one conditional subtract-p before entering the combination.
4. cx = (r0 - r1 - r1) mod p; cy = -2*(r2 - r0 - r1) mod p. Both outputs
   are canonical (0 <= coord < p). Negation is a subtraction from an
   implicit zero minuend, never p - x: a zero cross term must stay zero.
   Canonicalize semi-reduced intermediates before the modular double and
   the negate; feeding a value in [p, 2p) straight into the negate breaks
   the masked add-back contract.

C entry point (c2plan9 slice expansion):
`void Fp2MulAbUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *b, int64_t blen, const uint64_t *p, int64_t plen, uint64_t *w, int64_t wlen, uint64_t p0inv)`
with n = min(clen, alen, blen)/2 floored to plen and to wlen/9. c must be
disjoint from a, b, p and w; w is a caller-owned scratch of 9*n limbs
(wide[2n], r0, r1, r2, ta, tb, p2, t), never heap-allocated in the hot path.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`, all existing, no additions:

- `kp_fp_mul_wide_u64`: n-limb schoolbook wide product.
- `kp_fp_mont_reduce_u64`: parameterized REDC, semi-reduced output < 2p.
- `kp_fp_reduce_chain_u64`: one conditional subtract-p canonicalization.
- `kp_fp_modadd_2p_u64`, `kp_fp_modsub_2p_u64`: semi-reduced add/sub.
- `kp_fp_add_chain_u64`: the plain chain used for p2 = 2*p.
- `kp_fp_moddouble_u64`, `kp_fp_neg_mod_u64`: canonical double and negate.

## Constant-time rules

- No data-dependent branches or memory access; all corrections ride on
  borrow masks.
- Do not vectorize the serial carry chains; the wide product and REDC are
  inherently scalar on this family.
- Pass p and p0inv as parameters; never reference global modulus symbols
  and never hardcode a specific limb count or prime constant.

## Known hazards from the upstream history

The a*b*u pipeline writes two interleaved coordinates, so the family's
store-slot typo hazard applies doubly: an upstream arm64 fix series (2023-07)
was four one-token store-slot mistakes that compile cleanly and only fail on
computed results. Check every store slot against the coordinate contract.

The subtract-from-zero idiom lands its result in a different register bank
than the minuend on both architectures; when porting the assembly shape,
track which bank holds the final value or the wrong operand gets negated.

One canonical build tag gates the whole assembly file; do not mix runtime
feature dispatch inside these leaf routines.

## Verification

Differential oracle: with a big-integer reference compute
cx = (ay*by - 2*ax*bx) mod p and cy = (-2*(ax*by + ay*bx)) mod p in the
Montgomery domain (scale by R consistently on both sides). Cover at minimum:
a = 0, b = 0, b = one-element (result equals the Montgomery encoding of a),
cx negative wrap, cross term cancel, ta = 2p-1 upper bound, n in {1, 2, 3, 4},
p-readonly and w-readonly checksums, w shorter than 9n flooring, and
c-aliasing-a or c-aliasing-b rejected as out of contract.
