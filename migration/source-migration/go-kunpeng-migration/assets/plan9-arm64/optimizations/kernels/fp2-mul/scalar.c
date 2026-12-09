#include <stdint.h>
#include "crypto_storage_ops.h"

/* c = a * b over the quadratic extension GF(p)[u]/(u^2 + 2), for elements
 * a = (a0, a1) and b = (b0, b1) and c = (c0, c1) stored as two consecutive
 * n-limb little-endian coordinates (u^0 term at offset 0, u^1 term at offset
 * n). Coordinates are canonical Montgomery representatives: coordinate ==
 * value * R mod p with R = 2^(64*n) and 0 <= coordinate < p. The extension
 * generator satisfies u^2 = -2, so:
 *   c0 = a0*b0 - 2*a1*b1 (mod p)
 *   c1 = a0*b1 + a1*b0   (mod p)
 * evaluated in the Karatsuba shape of the reference oracle:
 *   r00 = a0*b0; r11 = a1*b1; c1 = (a0+a1)*(b0+b1) - r00 - r11; c0 = r00 - 2*r11.
 * Every coordinate product is a Montgomery multiplication (zero-filled wide
 * schoolbook product, REDC, then one canonical conditional subtract); every
 * sum/difference is a masked semi-reduced modular correction against a
 * pre-materialized doubled modulus 2p. Inputs and outputs stay in the
 * Montgomery domain (op is NOT representation-agnostic).
 * Precondition: p odd with 4*p <= 2^(64*n) (zero-pad the top limbs of tight
 * primes to meet the slack contract); 0 <= every input coordinate < p;
 * p0inv = -p[0]^(-1) mod 2^64. Constant-time: no data-dependent branches or
 * memory access. c, a, b and scratch must be pairwise disjoint (in-place
 * c == a or c == b corrupts an input coordinate before it is consumed); p is
 * read-only; scratch needs 5*n limbs (wide product 2n, doubled modulus n,
 * two Karatsuba sum slots n each). n = min(clen, alen, blen)/2 floored to
 * plen and to scratchlen/5; n = 0 or an odd limb count floor writes nothing
 * beyond the floored prefix. */
static void fp2_mulmont_u64(uint64_t *r, const uint64_t *x, const uint64_t *y, const uint64_t *p, int64_t n, uint64_t p0inv, uint64_t *w) {
    for (int64_t i = 0; i < 2 * n; i++) {
        w[i] = 0;
    }
    kp_fp_mul_wide_u64(w, x, y, n);
    kp_fp_mont_reduce_u64(r, w, p, n, p0inv); /* r in [0, 2p), semi-reduced */
    kp_fp_reduce_chain_u64(r, p, n);          /* canonical: 0 <= r < p */
}

void Fp2MulScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *b, int64_t blen, const uint64_t *p, int64_t plen, uint64_t p0inv, uint64_t *scratch, int64_t scratchlen) {
    int64_t n = clen < alen ? clen : alen;
    if (blen < n) {
        n = blen;
    }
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
    uint64_t *w = scratch;       /* 2n limbs: wide-product scratch */
    uint64_t *p2 = scratch + 2 * n; /* n limbs: doubled modulus 2p */
    uint64_t *sa = scratch + 3 * n; /* n limbs: a0 + a1, then c1 staging */
    uint64_t *sb = scratch + 4 * n; /* n limbs: b0 + b1, then cross term */
    (void)kp_fp_add_chain_u64(p2, p, p, n); /* carry-out is 0 under 4p <= 2^(64n) */

    /* r00 -> c[0..n), r11 -> c[n..2n), both canonical. */
    fp2_mulmont_u64(c, a, b, p, n, p0inv, w);
    fp2_mulmont_u64(c + n, a + n, b + n, p, n, p0inv, w);

    /* Karatsuba cross term: m = (a0+a1)*(b0+b1), canonical in sb. */
    (void)kp_fp_modadd_2p_u64(sa, a, a + n, p2, n);
    (void)kp_fp_modadd_2p_u64(sb, b, b + n, p2, n);
    for (int64_t i = 0; i < 2 * n; i++) {
        w[i] = 0;
    }
    kp_fp_mul_wide_u64(w, sa, sb, n);
    kp_fp_mont_reduce_u64(sb, w, p, n, p0inv);
    kp_fp_reduce_chain_u64(sb, p, n);

    /* c1 = m - r00 - r11: staged in sa, then copied to the u^1 slot. */
    (void)kp_fp_modsub_2p_u64(sa, sb, c, p2, n);
    (void)kp_fp_modsub_2p_u64(sa, sa, c + n, p2, n);

    /* c0 = r00 - 2*r11: double r11 (canonical input -> canonical result),
     * subtract from r00 in the c[0..n) slot itself. */
    kp_fp_moddouble_u64(sb, c + n, p, n);
    (void)kp_fp_modsub_2p_u64(c, c, sb, p2, n);
    kp_fp_copy_limb_u64(c + n, sa, n);

    /* Canonicalize both coordinates from the semi-reduced [0, 2p) range. */
    kp_fp_reduce_chain_u64(c, p, n);
    kp_fp_reduce_chain_u64(c + n, p, n);
}
