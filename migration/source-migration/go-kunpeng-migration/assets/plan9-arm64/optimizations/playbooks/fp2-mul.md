# fp2-mul: general GF(p^2) multiplication over GF(p)[u]/(u^2 + 2)

## When to use

The source functions compute the full two-operand product of two quadratic
extension elements, typically named like gfp2Mul or fp2Mul with a Go shape
`func gfp2Mul(c, a, b *elem)` over GF(p)[u]/(u^2 + 2), where an element is a
u^0 term plus a u^1 term stored as two consecutive n-limb little-endian
coordinates. This asset covers only the general binary multiply; the unary
multiply-by-generator step (mulU/mulU1/mulByU stems) is the fp2-mul-u
operator, and coordinate copies are the fpfield copy operators. match_rules
are mutually exclusive in both directions: this operator excludes every
mulu/mulbyu/twistmulu spelling plus the copy, square, add/sub/neg/inv and
wide/fixed-width multiply stems, and no existing operator claims the plain
gfp2mul/fp2mul/quadmul stems.

## Semantics

With u^2 = -2, for a = (a0, a1) and b = (b0, b1):

- c0 = a0*b0 - 2*a1*b1 (mod p)
- c1 = a0*b1 + a1*b0   (mod p)

Evaluate in the Karatsuba shape of the reference oracle: r00 = a0*b0,
r11 = a1*b1, c1 = (a0+a1)*(b0+b1) - r00 - r11, c0 = r00 - 2*r11. Three
coordinate multiplies replace four, at the cost of two modular sums.

Domain rules:

- Coordinates are canonical Montgomery representatives: value * R mod p with
  R = 2^(64*n), 0 <= coordinate < p. The kernel is NOT representation
  agnostic: a plain-domain caller gets abR^-1-shaped results.
- Each coordinate product is a Montgomery multiplication: zero-fill the 2n
  wide scratch, kp_fp_mul_wide_u64, kp_fp_mont_reduce_u64 (semi-reduced
  [0, 2p)), then kp_fp_reduce_chain_u64 back to canonical [0, p).
- Every cross-term sum/difference rides the semi-reduced primitives
  (kp_fp_modadd_2p_u64 / kp_fp_modsub_2p_u64). Both need a materialized
  doubled-modulus buffer 2p in scratch; kp_fp_moddouble_u64 needs a canonical
  (< p) input, which the canonicalizing mulmod already guarantees for r11.
- Finish with one kp_fp_reduce_chain_u64 per output coordinate: intermediate
  differences are only semi-reduced, so skipping the final subtract leaves
  results in [p, 2p).
- Slack contract: 4*p <= 2^(64*n) and p odd. A prime whose top bits touch the
  limb boundary (a 256-bit prime in four limbs) must be zero-padded into one
  more limb, otherwise the add carry-out and the REDC bound break. p0inv =
  -p[0]^-1 mod 2^64.

C entry point (c2plan9 slice expansion):
`void Fp2MulScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *b, int64_t blen, const uint64_t *p, int64_t plen, uint64_t p0inv, uint64_t *scratch, int64_t scratchlen)`
with n = min(clen, alen, blen)/2 floored to plen and to scratchlen/5
(scratch layout: wide product 2n, 2p n, two sum slots n each). c, a, b and
scratch are pairwise disjoint; n = 0 writes nothing.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`, reused without additions:

- `kp_fp_mul_wide_u64(z, x, y, n)`: 2n-limb schoolbook product; z must be
  zero-filled on every call.
- `kp_fp_mont_reduce_u64(z, x, p, n, p0inv)`: REDC, z disjoint from x,
  semi-reduced output.
- `kp_fp_modadd_2p_u64` / `kp_fp_modsub_2p_u64`: masked semi-reduced
  corrections against the 2p buffer.
- `kp_fp_moddouble_u64`, `kp_fp_reduce_chain_u64`, `kp_fp_add_chain_u64`,
  `kp_fp_copy_limb_u64`.

## Constant-time rules

- No data-dependent branches; every correction is a borrow mask and a masked
  add-back chain.
- No secret-dependent memory addressing; no heap allocation, the caller owns
  c and scratch.
- Pass p, p0inv and scratch as parameters; never reference global modulus or
  Montgomery-constant symbols from leaf routines.

## Known hazards from the upstream history

Four upstream arm64 fixes in this family were one-token store-slot typos that
corrupt a single output coordinate, compile cleanly, and only fail on
computed results. Check every store slot against the c0/c1 coordinate
contract line by line when porting interleaved store sequences.

Order matters in the scratch reuse chain: the cross-term wide product must
consume sa and sb before either slot is overwritten (m lands in the sb slot,
c1 staging in sa), and r11 in c[n..2n) must survive until both the second
c1 subtraction and the c0 doubling are done.

The subtract-from-zero and double idioms land their results in a different
register bank than the minuend on both architectures; track which bank holds
the final result. One canonical build tag gates the assembly file.

## Verification

Differential oracle: the reference is the Karatsuba formula above over
canonical Montgomery inputs, cross-checked against the schoolbook formula
c0 = a0*b0 - 2*a1*b1, c1 = a0*b1 + a1*b0. Cover at minimum: u*u (c0 = p-2,
c1 = 0), Montgomery one times a, a == b squaring, zero operands, cross-term
sum just below and above p, 2*r11 just below and above p, n in {1, 2, 3, 4},
scratchlen below 5n, p-readonly checksum, and c-aliasing-a rejected as out of
contract.
