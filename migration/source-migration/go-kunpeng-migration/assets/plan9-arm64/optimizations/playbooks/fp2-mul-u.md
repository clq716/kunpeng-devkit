# fp2-mul-u: GF(p^2) multiply by the extension generator u

## When to use

The source functions compute a quadratic-extension element times the twist
generator u with u^2 = -2, typically named like mulU1, mulByU, fp2MulU1 or
twistMulU with a Go shape `func xxxMulU1(c, a *elem)` over GF(p)[u]/(u^2 + 2)
where an element is xu + y stored as two consecutive n-limb little-endian
coordinates. This asset only covers the unary multiply-by-u step; a general
two-operand GF(p^2) product or a coordinate copy is a different operator
(match_rules are mutually exclusive with the copy-family operators).

## Semantics

For a = (ax, ay):

- cx = ay: the u^0 coordinate passes through untouched. Port it with a plain
  limbwise copy (or one 32-byte vector load/store pair for 4-limb fields).
- cy = (-2 * ax) mod p: two canonical steps.
  1. Double: t = 2 * ax mod p. Self-add with carry capture, subtract p once
     with the carry folded into the borrow chain, masked add-back of p only
     when carry == 0 and borrow == 1.
  2. Negate: cy = -t mod p. Subtract from an implicit zero minuend limbwise,
     then masked add-back of p when the result was nonzero. Never compute
     p - t directly: t == 0 must stay 0, and p - 0 would yield p.
- No top-limb slack required: the double is correct for any p < 2^(64*n),
  including moduli where 4*p overflows the limb width. Results are canonical
  (0 <= cy < p). Correct for Montgomery-encoded inputs as well, because every
  step is plain mod-p arithmetic.

C entry point (c2plan9 slice expansion):
`void Fp2MulUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *p, int64_t plen)`
with n = min(clen, alen) / 2 floored to plen. c must be disjoint from a.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`:

- `kp_fp_moddouble_u64(z, x, p, n)`: z = 2x mod p, carry-aware, canonical.
- `kp_fp_neg_mod_u64(z, x, p, n)`: z = -x mod p via zero-minuend subtraction.
- Reused: `kp_fp_add_chain_u64`, `kp_fp_sub_chain_u64`,
  `kp_fp_add_masked_chain_u64`, `kp_fp_borrow_mask_u64`.

## Constant-time rules

- No data-dependent branches; corrections ride on borrow masks only.
- No secret-dependent memory addressing; the pass-through coordinate is a
  fixed-shape copy, never a memcpy with a variable length.
- Pass the modulus p as a parameter; do not reference global modulus symbols
  from leaf routines.

## Known hazards from the upstream history

Four upstream arm64 fixes in this family were one-token store-slot typos in
complete point-formula routines: a store written to the x-slot where the
z-slot was meant corrupts a single output coordinate, passes the build, and
only fails on computed results. Check every store slot against the coordinate
contract line by line when porting interleaved store sequences.

The subtract-from-zero idiom lands its result in a different register bank on
each architecture (the raw difference and the difference-plus-modulus live in
one bank, the selected result in another). Track which bank holds the final
result; picking the wrong bank silently negates the wrong operand.

One canonical build tag gates the whole assembly file; never mix dispatch on
runtime feature bits inside these leaf routines.

## Verification

Differential oracle: the generic reference is
`t = 2*ax mod p; cx = ay; cy = (p - t) mod p` (with the t == 0 special case).
Cover at minimum: ax == 0, ax == p-1, 2*ax just below and just above p, a
carry-producing ax, ay == 0, n in {1, 2, 3, 4}, p-readonly checksum, and
c-aliasing-a rejected as out of contract.
