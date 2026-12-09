#include <stdint.h>
#include "crypto_storage_ops.h"

/* c = a^2 over the quadratic extension GF(p)[u]/(u^2 + 2), for
 * a = (a0, a1) and c = (c0, c1) stored as two consecutive n-limb little-endian
 * coordinates (u^0 term at offset 0, u^1 term at offset n). Coordinates are
 * canonical Montgomery representatives: coordinate == value * R mod p with
 * R = 2^(64*n) and 0 <= coordinate < p. The extension generator satisfies
 * u^2 = -2, so:
 *   c0 = a0^2 - 2*a1^2 (mod p)
 *   c1 = 2*a0*a1       (mod p)
 * evaluated in the complex-squaring shape of the reference oracle, which needs
 * two coordinate multiplies instead of the three of a general GF(p^2) product:
 *   t_sum  = a0 + a1
 *   t_diff = a0 - 2*a1
 *   t3     = t_sum * t_diff = a0^2 - 2*a1^2 - a0*a1
 *   t0     = a0 * a1
 *   c0 = t3 + t0,  c1 = t0 + t0
 * Every coordinate product is a Montgomery multiplication (zero-filled wide
 * schoolbook product, REDC, then one canonical conditional subtract); every
 * sum/difference is a masked semi-reduced modular correction against a
 * pre-materialized doubled modulus 2p. Inputs and outputs stay in the
 * Montgomery domain (op is NOT representation-agnostic).
 * Precondition: p odd with 4*p <= 2^(64*n) (zero-pad the top limbs of tight
 * primes to meet the slack contract); 0 <= every input coordinate < p;
 * p0inv = -p[0]^(-1) mod 2^64. Constant-time: no data-dependent branches or
 * memory access. c, a and scratch must be pairwise disjoint (c == a corrupts
 * the u^1 coordinate before the cross product consumes it); p is read-only;
 * scratch needs 5*n limbs (doubled modulus n, sum slot n, difference slot n,
 * wide product 2n). n = min(clen, alen)/2 floored to plen and to scratchlen/5;
 * n = 0 or an odd limb-count floor writes nothing beyond the floored prefix.
 * All large temporaries live in caller-owned scratch, so the ported Plan 9
 * body keeps the 512-byte NOSPLIT frame budget with a zero-sized frame. */
static void fp2_mulmont_u64(uint64_t *r, const uint64_t *x, const uint64_t *y, const uint64_t *p, int64_t n, uint64_t p0inv, uint64_t *w) {
    for (int64_t i = 0; i < 2 * n; i++) {
        w[i] = 0;
    }
    kp_fp_mul_wide_u64(w, x, y, n);
    kp_fp_mont_reduce_u64(r, w, p, n, p0inv); /* r in [0, 2p), semi-reduced */
    kp_fp_reduce_chain_u64(r, p, n);          /* canonical: 0 <= r < p */
}

void Fp2SquareScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *p, int64_t plen, uint64_t p0inv, uint64_t *scratch, int64_t scratchlen) {
    int64_t n = clen < alen ? clen : alen;
    n >>= 1;
    if (plen < n) {
        n = plen;
    }
    if ((scratchlen / 5) < n) {
        n = scratchlen / 5;
    }
    if (n <= 0) {
        return;
    }
    uint64_t *p2 = scratch;            /* n limbs: doubled modulus 2p */
    uint64_t *tsum = scratch + n;      /* n limbs: a0 + a1, then c0 staging */
    uint64_t *tdiff = scratch + 2 * n; /* n limbs: 2*a1, then a0 - 2*a1, then t3 */
    uint64_t *w = scratch + 3 * n;     /* 2n limbs: wide-product scratch */
    (void)kp_fp_add_chain_u64(p2, p, p, n); /* carry-out is 0 under 4p <= 2^(64n) */

    /* Complex-squaring operands: t_sum = a0 + a1, t_diff = a0 - 2*a1. */
    (void)kp_fp_modadd_2p_u64(tsum, a, a + n, p2, n);
    kp_fp_moddouble_u64(tdiff, a + n, p, n);           /* canonical 2*a1 */
    (void)kp_fp_modsub_2p_u64(tdiff, a, tdiff, p2, n); /* semi-reduced */

    /* t0 = a0*a1 lands in the u^1 slot of c and stays there while c0 is
     * assembled; the two coordinate products therefore must both run before
     * anything is written into c[0..n). */
    fp2_mulmont_u64(c + n, a, a + n, p, n, p0inv, w);
    /* t3 = t_sum * t_diff: consumes both slots, result lands in tdiff. */
    fp2_mulmont_u64(tdiff, tsum, tdiff, p, n, p0inv, w);

    /* c0 = t3 + t0: staged in tsum (canonical in, semi-reduced out). */
    (void)kp_fp_modadd_2p_u64(tsum, tdiff, c + n, p2, n);
    kp_fp_copy_limb_u64(c, tsum, n);
    kp_fp_reduce_chain_u64(c, p, n); /* canonicalize from the semi-reduced [0, 2p) */

    /* c1 = 2*t0 in place: kp_fp_moddouble_u64 maps a canonical input to a
     * canonical output, so c1 needs no extra final subtract. */
    kp_fp_moddouble_u64(c + n, c + n, p, n);
}
