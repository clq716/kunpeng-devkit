# fp2-square: constant-time GF(p^2) squaring over GF(p)[u]/(u^2 + 2)

## When to use

The source function squares one quadratic extension element, typically named
like gfp2Square or fp2Sqr with a Go shape `func gfp2Square(c, a *elem)` over
GF(p)[u]/(u^2 + 2), where an element is a u^0 term plus a u^1 term stored as
two consecutive n-limb little-endian coordinates. Only the unary square is
covered: fp2-mul owns the general two-operand multiply, fp2-mul-u /
fp2-mulab-u own the multiply-by-generator steps, fpfield-copy owns copies.
match_rules are mutually exclusive in both directions: claimed stems are only
square/sqr words (gfp2sqr, gfp2square, fp2sqr, fp2square, sqr2, square2),
excluding every mul spelling, the squareu/sqru and copy stems, the fpfield
squaring stems (sqrp, gfpsqr), and gfp2SquareU (a distinct future operator).

## Semantics

With u^2 = -2, for a = (a0, a1):

- c0 = a0^2 - 2*a1^2 (mod p)
- c1 = 2*a0*a1       (mod p)

Evaluate in the complex-squaring shape of the reference oracle; two coordinate
multiplies replace the three of a general product: t_sum = a0 + a1,
t_diff = a0 - 2*a1, t3 = t_sum*t_diff, t0 = a0*a1, c0 = t3 + t0, c1 = t0 + t0.

Domain rules:

- Coordinates are canonical Montgomery representatives: value * R mod p with
  R = 2^(64*n), 0 <= coordinate < p. NOT representation agnostic: a
  plain-domain caller gets a^2*R^-1-shaped results.
- Each coordinate product is a Montgomery multiplication: zero-fill the 2n
  wide scratch, kp_fp_mul_wide_u64, kp_fp_mont_reduce_u64 (semi-reduced
  [0, 2p)), then kp_fp_reduce_chain_u64 back to canonical [0, p). Semi-reduced
  operands below 2p may feed the product; 4*p <= 2^(64*n) keeps the wide
  product inside the REDC bound.
- Cross-term sums/differences ride kp_fp_modadd_2p_u64 / kp_fp_modsub_2p_u64,
  both needing a materialized doubled-modulus buffer 2p in scratch.
  kp_fp_modsub_2p_u64 tolerates z aliasing its y operand exactly; t_diff
  reuses its own slot. Range asymmetry: c0 exits the c0 modadd semi-reduced
  and needs the final kp_fp_reduce_chain_u64; c1 from kp_fp_moddouble_u64
  (canonical in, canonical out) needs no extra subtract.
- Slack contract: 4*p <= 2^(64*n) and p odd. Zero-pad tight primes (a 256-bit
  prime in four limbs must live in five limbs) or the add carry-out and the
  REDC bound break. p0inv = -p[0]^-1 mod 2^64.

C entry point (c2plan9 slice expansion):
`void Fp2SquareScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *p, int64_t plen, uint64_t p0inv, uint64_t *scratch, int64_t scratchlen)`
with n = min(clen, alen)/2 floored to plen and to scratchlen/5 (scratch
layout: 2p n, sum slot n, difference slot n, wide product 2n). c, a and
scratch are pairwise disjoint; n = 0 writes nothing.

## Primitives

From `atoms/primitives/crypto_storage_ops.h`, reused without additions:
kp_fp_mul_wide_u64 (zero-fill z each call), kp_fp_mont_reduce_u64 (semi-reduced
out, z disjoint from x), kp_fp_modadd_2p_u64 / kp_fp_modsub_2p_u64 (masked
corrections against 2p), kp_fp_moddouble_u64, kp_fp_reduce_chain_u64,
kp_fp_add_chain_u64, kp_fp_copy_limb_u64.

## Constant-time rules

No data-dependent branches: every correction is a borrow mask and a masked
add-back chain; no secret-dependent memory addressing; no heap allocation;
the caller owns c and scratch. All large temporaries live in caller scratch so
the ported Plan 9 body fits the 512-byte NOSPLIT frame budget with frame $0.
Pass p, p0inv and scratch as parameters; never reference global modulus or
Montgomery-constant symbols from leaf routines.

## Known hazards from the upstream history

Four upstream arm64 fixes in this family (2023-07, complete add/double store
slots plus one grammar cleanup) were one-token store-slot typos that compile
cleanly and only fail on computed results; check every store slot against the
c0/c1 coordinate contract.

The inline double and add idioms read one register bank and write another
(amd64 doubles its accumulator bank into a second bank with CMOVQCS on CF;
arm64 doubles the source bank into a second bank with CSEL CC on the arm64
inverted no-borrow carry), and the same files carry lookalike variants that
write the result back to the source bank; picking the wrong variant silently
swaps an output coordinate. A register-move reduction pass later keeps the
live t0 product in the second bank across an unrelated reload of the dead
bank instead of spilling it to a frame slot; reload only the dead bank. amd64
cannot do this: XMM banks relay through named frame slots around internal
CALLs, and the slot parking the result pointer must be zeroed before RET to
keep Go GC liveness accurate.

Order matters in the scratch reuse chain: the second coordinate product must
consume t_sum and t_diff before either slot is overwritten, and t0 parked in
c[n..2n) must survive until the c0 modadd finishes; write nothing into c[0..n)
before both products consume a.

## Verification

Differential oracle: the tower formula over canonical Montgomery inputs,
cross-checked against the complex-squaring shape. Cover at minimum: u*u
(c0 = p-2, c1 = 0), Montgomery one squared stays one, zero and p-1
coordinates, a0+a1 and a0-2*a1 near the p boundary, n in {1, 2, 3, 4, 5},
scratchlen below 5n, p-readonly checksum, c-aliasing-a out of contract.
