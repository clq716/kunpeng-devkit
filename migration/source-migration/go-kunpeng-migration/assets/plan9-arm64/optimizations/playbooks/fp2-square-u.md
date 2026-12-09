# fp2-square-u: unary GF(p^2) square scaled by the extension generator u

## When to use

The source functions compute the square of one quadratic-extension element
multiplied once more by the twist generator u, typically named `gfp2SquareU`,
`fp2SquareU` or `SquareU` with a Go shape `func xxxSquareU(c, a *elem)` over
GF(p)[u]/(u^2 + 2) where an element is xu + y stored as two consecutive
n-limb little-endian coordinates. This asset covers only the unary
a^2 * u form; the plain square is a distinct operator (staged in parallel),
the unary a * u step is fp2-mul-u, the binary a * b * u product is
fp2-mulab-u. The match_rules claim only the squareu/sqru stems and exclude
the mulu, mulbyu and mulabu stems in both directions.

## Semantics

For a = (ax, ay) with u^2 = -2:

- cx = ay*ay - 2*ax*ax (mod p)
- cy = -4*ax*ay (mod p)

Two base-field products in complex-squaring shape, each fused with a
Montgomery wide reduction (REDC), so the operation stays in the caller's
Montgomery domain: aR in gives (a^2*u)*R out. The u scaling changes the
coordinate assignment relative to the plain square (which yields
2*ax*ay in x and ay^2 - 2*ax^2 in y): the (ay - 2*ax)*(ax + ay) product
lands in x, and the cross term is doubled twice and negated into y. Do not
implement this as a plain square followed by a post-multiply of one
coordinate; both coordinates move.

Pipeline:

1. p2 = 2*p as a literal integer via a plain add chain (top-limb slack
   4*p <= 2^(64n) keeps the carry-out at zero). Never derive p2 with a
   modular self-double: that reduces 2*p back to p and corrupts every
   semi-reduced correction downstream.
2. ta = ax + ay semi-reduced (< 2p) via modadd; td = 2*ax canonical via
   moddouble (it requires a canonical input); tb = ay - td semi-reduced
   via modsub. ta*tb < 4p^2 <= p*R stays inside the REDC contract.
3. r1 = REDC(ta*tb), r2 = REDC(ax*ay), each canonicalized with one
   conditional subtract-p before entering the combination.
4. cx = (r1 + r2) mod p canonicalized; cy = -(4*r2) mod p via two
   canonical doubles then a negate. Negation is a subtraction from an
   implicit zero minuend, never p - x: a zero cross term must stay zero.
   Canonicalize before every double and the negate; feeding a value in
   [p, 2p) straight into the negate breaks the masked add-back contract.

C entry point (c2plan9 slice expansion):
`void Fp2SquareUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *p, int64_t plen, uint64_t *w, int64_t wlen, uint64_t p0inv)`
with n = min(clen, alen)/2 floored to plen and to wlen/8. c must be
disjoint from a, p and w; w is a caller-owned scratch of 8*n limbs
(wide[2n], ta, tb, r1, r2, td, p2), never heap-allocated in the hot path.
The NOSPLIT frame budget stays under 512 bytes: all temporaries live in
the caller-provided w, not in callee stack frames.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`, all existing, no additions:

- `kp_fp_mul_wide_u64`: n-limb schoolbook wide product; it accumulates
  into z, so re-zero the 2n-limb buffer before each of the two calls.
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
  or hardcode a limb count or prime constant.

## Known hazards from the upstream history

The double-then-negate tail (cy) and the cross-term destination are exactly
where the family's store-slot typo hazard bites: an upstream arm64 fix
series (2023-07) was four one-token store-slot mistakes that compile cleanly
and only fail on computed results. Check every store slot against the
coordinate contract for the variant being ported.

The subtract-from-zero idiom lands its result in a different register bank
than the minuend on both architectures; when porting the assembly shape,
track which bank holds the final value or the wrong operand gets negated.

One canonical build tag gates the whole assembly file; do not mix runtime
feature dispatch inside these leaf routines.

## Verification

Differential oracle: with a big-integer reference compute
cx = (ay*ay - 2*ax*ax) mod p and cy = (-4*ax*ay) mod p in the Montgomery
domain (scale by R consistently on both sides). Cover at minimum: a = 0
(result zero), ax = 0, ay = 0, ax = ay (cx wraps negative, cy stays a
fourth power sign-flipped), ta = 2p-1 upper bound, n in {1, 2, 3, 4},
p-readonly and w-readonly checksums, w shorter than 8n flooring, and
c-aliasing-a rejected as out of contract.
